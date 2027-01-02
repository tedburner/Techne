"""Local, append-only round checkpoints. No commands are executed from saved data."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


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


def git_cmd(*args):
    result = subprocess.run(["git", *args], capture_output=True, check=True)
    return os.fsdecode(result.stdout.rstrip(b"\r\n"))


def git(*args):
    return git_cmd("rev-parse", *args)


def save(directory, state):
    # Publish only complete snapshots. Two writers cannot claim the same revision.
    state["revision"] += 1
    state["updated"] = datetime.now(timezone.utc).isoformat()
    dest = directory / f'{state["revision"]:08d}.json'
    with tempfile.NamedTemporaryFile(dir=directory, delete=False, mode="w", encoding="utf-8") as tmp:
        json.dump(state, tmp, ensure_ascii=False)
    try:
        os.link(tmp.name, dest)
    finally:
        Path(tmp.name).unlink()


def run(args):
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", args.run):
        raise ValueError("use a lowercase run id with digits, hyphens or underscores")
    git_dir = Path(git("--absolute-git-dir")).resolve()
    base = autopilot_home()
    wt_dir = base / worktree_key(git_dir)
    directory = wt_dir / args.run
    legacy = git_dir / "techne-autopilot" / args.run
    if args.action != "init" and not directory.exists() and legacy.is_dir():
        directory = legacy
    if directory.is_symlink() or directory.parent.is_symlink() or base.is_symlink():
        raise ValueError("refusing symlinked checkpoint directory")
    head = git("--verify", "HEAD")
    branch = git("--abbrev-ref", "HEAD")
    dirty = bool(git_cmd("status", "--porcelain"))
    if args.action == "init":
        if args.limit < 1 or not args.goal.strip():
            raise ValueError("provide a goal and positive round limit")
        if args.task_limit is not None and args.task_limit < 1:
            raise ValueError("task limit must be positive")
        directory.mkdir(mode=0o700, parents=True, exist_ok=False)
        state = dict(revision=0, goal=args.goal, limit=args.limit, round=0, stalled=0,
                     status="ready", head=head, branch=branch)
        if args.task_limit is not None:
            state["taskLimit"] = args.task_limit
        try:
            save(directory, state)
        except Exception:
            shutil.rmtree(directory, ignore_errors=True)
            raise
        return state
    latest = max(directory.glob("[0-9]*.json"), default=None)
    if latest is None:
        raise ValueError("no checkpoint for this run")
    state = json.loads(latest.read_text(encoding="utf-8"))
    if args.action == "status":
        return dict(state, currentHead=head, currentBranch=branch, dirty=dirty,
                    baselineChanged=(state["head"], state["branch"]) != (head, branch))
    if args.revision != state["revision"]:
        raise ValueError("stale revision, inspect status")
    if args.action == "resume":
        if state["status"] not in ("paused", "blocked", "ready", "stuck") or state["round"] >= state["limit"]:
            raise ValueError("run cannot resume, inspect status")
        if not args.review.strip():
            raise ValueError("record the reconciliation evidence")
        if state["status"] == "stuck":
            state["stalled"] = 0
        if args.task_id:
            tasks = state.get("tasks", {})
            if args.task_id not in tasks:
                raise ValueError("unknown task id")
            if state.get("taskLimit") and tasks[args.task_id]["rounds"] >= state["taskLimit"]:
                raise ValueError("task round limit reached")
            tasks[args.task_id]["stalled"] = 0
            tasks[args.task_id]["status"] = "ready"
        state.update(status="ready", review=args.review, head=head, branch=branch)
    elif args.action == "begin":
        if state["status"] != "ready":
            raise ValueError("round already active or run stopped")
        if (state["head"], state["branch"]) != (head, branch):
            raise ValueError("baseline changed, reconcile before starting a new run")
        if not args.task.strip():
            raise ValueError("provide a task for this round")
        task_id = args.task_id
        if task_id:
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", task_id):
                raise ValueError("invalid task id")
            tasks = state.setdefault("tasks", {})
            entry = tasks.setdefault(task_id, {"rounds": 0, "stalled": 0, "status": "ready"})
            if entry["status"] == "stuck":
                raise ValueError("task is stuck, reconcile and resume task first")
            if state.get("taskLimit") and entry["rounds"] >= state["taskLimit"]:
                raise ValueError("task round limit reached")
            entry["rounds"] += 1
            entry["status"] = "active"
            state["currentTaskId"] = task_id
        else:
            state.pop("currentTaskId", None)
        # Previous evidence stays in the immutable snapshot for its own round.
        state.pop("evidence", None)
        state.pop("next", None)
        state.update(status="active", task=args.task, round=state["round"] + 1)
    else:
        if state["status"] != "active" or not args.evidence.strip():
            raise ValueError("finish requires an active round and evidence")
        task_id = state.pop("currentTaskId", None)
        stalled = state["stalled"]
        if task_id and task_id in state.get("tasks", {}):
            entry = state["tasks"][task_id]
            if args.outcome == "stalled":
                entry["stalled"] += 1
            elif args.outcome == "progress":
                entry["stalled"] = 0
            if args.outcome in ("done", "blocked", "paused"):
                entry["status"] = args.outcome
            elif entry["stalled"] >= 2:
                entry["status"] = "stuck"
            elif state.get("taskLimit") and entry["rounds"] >= state["taskLimit"]:
                entry["status"] = "limit"
            else:
                entry["status"] = "ready"
            status = args.outcome
            if status in ("progress", "stalled"):
                status = "limit" if state["round"] >= state["limit"] else "ready"
        else:
            if args.outcome == "stalled":
                stalled += 1
            elif args.outcome == "progress":
                stalled = 0
            status = args.outcome
            if status in ("progress", "stalled"):
                status = "ready"
                if state["round"] >= state["limit"]:
                    status = "limit"
                elif stalled >= 2:
                    status = "stuck"
        state.update(status=status, stalled=stalled, evidence=args.evidence, next=args.next,
                     head=head, branch=branch)
    save(directory, state)
    return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run")
    modes = parser.add_subparsers(dest="action", required=True)
    init = modes.add_parser("init")
    init.add_argument("--goal", required=True)
    init.add_argument("--limit", type=int, required=True)
    init.add_argument("--task-limit", type=int, default=None)
    modes.add_parser("status")
    begin = modes.add_parser("begin")
    begin.add_argument("--task", required=True)
    begin.add_argument("--task-id", default=None)
    finish = modes.add_parser("finish")
    finish.add_argument("--outcome", choices=["progress", "stalled", "done", "blocked", "paused"], required=True)
    finish.add_argument("--evidence", required=True)
    finish.add_argument("--next", default="")
    resume = modes.add_parser("resume")
    resume.add_argument("--review", required=True)
    resume.add_argument("--task-id", default=None)
    for command in (begin, finish, resume):
        command.add_argument("--revision", required=True, type=int)
    try:
        print(json.dumps(run(parser.parse_args()), ensure_ascii=False))
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        sys.exit(f"Checkpoint failed: {error}")


if __name__ == "__main__":
    main()
