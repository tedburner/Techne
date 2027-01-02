"""Read-only project state snapshot for Autopilot recovery (Git, Autopilot, Shipyard, Maestro)."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

OP_MARKERS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer")


def techne_home():
    env = os.environ.get("TECHNE_HOME")
    return Path(env).expanduser() if env else Path.home() / ".techne"


def autopilot_home():
    env = os.environ.get("AUTOPILOT_HOME")
    return Path(env).expanduser() if env else techne_home() / "autopilot"


def worktree_key(git_dir):
    resolved = Path(git_dir).resolve()
    raw_name = resolved.parent.name if resolved.name == ".git" else resolved.name
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", raw_name).strip("-")[:32] or "repo"
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:12]
    return f"{slug}-{digest}"


def git_run(root, *args, check=True):
    proc = subprocess.run(["git", "-C", str(root), "--no-optional-locks", *args],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and proc.returncode:
        raise ValueError(f"git {args[0]} failed ({proc.returncode})")
    return proc.returncode, os.fsdecode(proc.stdout.rstrip(b"\r\n"))


def is_ancestor(root, ancestor, descendant):
    code, _ = git_run(root, "merge-base", "--is-ancestor", ancestor, descendant, check=False)
    return code == 0


def collect_git(root):
    _, top = git_run(root, "rev-parse", "--show-toplevel")
    repo = Path(top).resolve()
    _, git_dir_raw = git_run(repo, "rev-parse", "--absolute-git-dir")
    git_dir = Path(git_dir_raw).resolve()
    _, common_raw = git_run(repo, "rev-parse", "--git-common-dir")
    common_dir = (repo / common_raw).resolve()
    code_head, head = git_run(repo, "rev-parse", "--verify", "HEAD", check=False)
    head = head if code_head == 0 else None
    code_sym, sym = git_run(repo, "symbolic-ref", "--quiet", "HEAD", check=False)
    branch = sym.removeprefix("refs/heads/") if code_sym == 0 else ("HEAD" if head else None)
    _, status_out = git_run(repo, "status", "--porcelain")
    op_in_progress = any((git_dir / m).exists() for m in OP_MARKERS)
    return {
        "root": str(repo),
        "branch": branch,
        "head": head,
        "dirty": bool(status_out),
        "operationInProgress": op_in_progress,
    }, repo, git_dir, common_dir


def collect_autopilot(git_dir, head, branch, run_filter=None):
    bases = [autopilot_home() / worktree_key(git_dir), git_dir / "techne-autopilot"]
    seen = set()
    runs = []
    for base in bases:
        if not base.is_dir() or base.is_symlink():
            continue
        for entry in sorted(base.iterdir()):
            if not entry.is_dir() or entry.is_symlink():
                continue
            if entry.name in seen:
                continue
            if run_filter and entry.name != run_filter:
                continue
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", entry.name):
                continue
            latest = max(entry.glob("[0-9]*.json"), default=None)
            if latest is None:
                continue
            seen.add(entry.name)
            try:
                state = json.loads(latest.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                runs.append({"run": entry.name, "error": "unreadable checkpoint"})
                continue
            tasks = state.get("tasks") or {}
            stuck_tasks = sorted(tid for tid, t in tasks.items() if isinstance(t, dict) and t.get("status") == "stuck")
            item = {
                "run": entry.name,
                "status": state.get("status"),
                "round": state.get("round"),
                "limit": state.get("limit"),
                "revision": state.get("revision"),
                "goal": state.get("goal"),
                "next": state.get("next", ""),
                "baselineChanged": (state.get("head"), state.get("branch")) != (head, branch),
            }
            if state.get("taskLimit") is not None:
                item["taskLimit"] = state["taskLimit"]
            if stuck_tasks:
                item["stuckTasks"] = stuck_tasks
            runs.append(item)
    return runs


def collect_maestro(repo, common_dir, head, branch):
    base = common_dir / "maestro"
    if not base.is_dir() or base.is_symlink():
        return []
    target_ref = f"refs/heads/{branch}" if branch and branch != "HEAD" else None
    workspaces = []
    for entry in sorted(base.iterdir()):
        meta = entry / "workspace.json"
        if not entry.is_dir() or entry.is_symlink() or not meta.is_file():
            continue
        try:
            info = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            workspaces.append({"task": entry.name, "error": "unreadable workspace metadata"})
            continue
        tree = Path(info.get("worktree", ""))
        exists = tree.is_dir() and not tree.is_symlink()
        item = {
            "task": info.get("task", entry.name),
            "branch": info.get("branch"),
            "worktree": str(tree),
            "exists": exists,
        }
        if exists:
            code_tip, tip = git_run(tree, "rev-parse", "--verify", "HEAD", check=False)
            if code_tip == 0:
                item["head"] = tip
                _, dirty_out = git_run(tree, "status", "--porcelain", "--ignored", "--untracked-files=all", check=False)
                item["dirtyOrIgnored"] = bool(dirty_out)
                same_target = bool(target_ref and head and target_ref == info.get("target"))
                merged = same_target and is_ancestor(repo, tip, head)
                patch_merged = merged
                if same_target and not merged:
                    code_ch, ch_out = git_run(repo, "cherry", head, tip, check=False)
                    patch_merged = code_ch == 0 and not any(line.startswith("+") for line in ch_out.splitlines())
                item["merged"] = merged
                item["patchMerged"] = patch_merged
        workspaces.append(item)
    return workspaces


def collect_shipyard(repo, shipyard_dir=None):
    target = Path(shipyard_dir).resolve() if shipyard_dir else (repo / "docs" / "shipyard")
    if not target.is_dir():
        if shipyard_dir:
            return {"available": False, "reason": "directory not found"}
        return None
    validator = Path(__file__).resolve().parents[2] / "shipyard" / "scripts" / "validate_shipyard.py"
    if not validator.is_file():
        return {"available": False, "reason": "shipyard validator not found"}
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(validator), str(target), "--status"],
        capture_output=True, encoding="utf-8", errors="replace",
    )
    if proc.returncode != 0:
        return {"available": False, "reason": "validator failed"}
    try:
        return json.loads(proc.stdout)
    except ValueError:
        return {"available": False, "reason": "invalid validator output"}


def build_snapshot(root, shipyard_dir=None, run_filter=None):
    git_info, repo, git_dir, common_dir = collect_git(root)
    autopilot = collect_autopilot(git_dir, git_info["head"], git_info["branch"], run_filter=run_filter)
    maestro = collect_maestro(repo, common_dir, git_info["head"], git_info["branch"])
    shipyard = collect_shipyard(repo, shipyard_dir=shipyard_dir)

    warnings = []
    if git_info["dirty"]:
        warnings.append("working tree has uncommitted changes")
    if git_info["operationInProgress"]:
        warnings.append("git operation in progress")
    for item in autopilot:
        if item.get("error"):
            warnings.append(f"autopilot run {item['run']}: {item['error']}")
        elif item.get("baselineChanged"):
            warnings.append(f"autopilot run {item['run']} baseline changed")
        if item.get("stuckTasks"):
            warnings.append(f"autopilot run {item['run']} has stuck tasks: {', '.join(item['stuckTasks'])}")
    for ws in maestro:
        if ws.get("error"):
            warnings.append(f"maestro workspace {ws['task']}: {ws['error']}")
        elif not ws.get("exists"):
            warnings.append(f"maestro worktree {ws['task']} directory missing")
        elif ws.get("dirtyOrIgnored"):
            warnings.append(f"maestro worktree {ws['task']} has dirty or ignored files")
    if isinstance(shipyard, dict):
        if shipyard.get("available") is False:
            warnings.append(f"shipyard unavailable: {shipyard.get('reason')}")
        elif shipyard.get("errors"):
            warnings.append(f"shipyard has {len(shipyard['errors'])} validation errors")
        for proj in shipyard.get("projects", []):
            if proj.get("errors"):
                warnings.append(f"shipyard project {proj.get('directory')} has {len(proj['errors'])} validation errors")

    result = {
        "git": git_info,
        "autopilot": autopilot,
        "maestro": maestro,
        "warnings": warnings,
    }
    if shipyard is not None:
        result["shipyard"] = shipyard
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--shipyard", type=Path, default=None,
                        help="Shipyard project or parent directory (auto-detects docs/shipyard if omitted)")
    parser.add_argument("--run", default=None, help="Filter to a single autopilot run id")
    args = parser.parse_args()
    try:
        print(json.dumps(build_snapshot(args.root, shipyard_dir=args.shipyard, run_filter=args.run),
                         ensure_ascii=False))
    except (OSError, ValueError) as error:
        sys.exit(f"Snapshot failed: {error}")


if __name__ == "__main__":
    main()
