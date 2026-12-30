"""Create, inspect or retire an isolated Maestro task from the target checkout."""
import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


def git(root, *args):
    proc = subprocess.run(["git", "-C", str(root), *args], stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE)
    if proc.returncode:
        raise ValueError(f"git {args[0]} failed ({proc.returncode})")
    return proc.stdout.decode("utf-8", "surrogateescape").rstrip("\r\n")


def is_ancestor(root, ancestor, descendant):
    proc = subprocess.run(
        ["git", "-C", str(root), "merge-base", "--is-ancestor", ancestor, descendant],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return proc.returncode == 0


def is_patch_merged(root, head, tip):
    out = git(root, "cherry", head, tip)
    return not any(line.startswith("+") for line in out.splitlines())


def manage(root, task, action, merged_commit=None):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", task):
        raise ValueError("invalid task id")
    root = Path(git(root, "rev-parse", "--show-toplevel")).resolve()
    common = (root / git(root, "rev-parse", "--git-common-dir")).resolve()
    record = common / "maestro" / task
    meta = record / "workspace.json"
    branch = "maestro/" + task
    target = git(root, "symbolic-ref", "HEAD")
    head = git(root, "rev-parse", "HEAD")
    if action == "create":
        if subprocess.run(["git", "-C", str(root), "show-ref", "--verify", "--quiet",
                           "refs/heads/" + branch]).returncode != 1:
            raise ValueError("cannot reserve a new task branch")
        if git(root, "status", "--porcelain"):
            raise ValueError("target checkout is dirty")
        record.mkdir(parents=True, exist_ok=False)
        # Reserve a unique sibling outside the checkout. Never reuse an existing path.
        tree = None
        try:
            tree = Path(tempfile.mkdtemp(prefix=f"maestro-{task}-", dir=root.parent)).resolve()
            info = dict(task=task, target=target, base=head, worktree=str(tree), branch=branch)
            meta.write_text(json.dumps(info), encoding="utf-8")
            git(root, "worktree", "add", "-b", branch, str(tree), head)
        except Exception:
            if tree and tree.exists():
                shutil.rmtree(tree, ignore_errors=True)
            shutil.rmtree(record, ignore_errors=True)
            raise
    info = json.loads(meta.read_text(encoding="utf-8"))
    tree = Path(info["worktree"])
    tree_resolved = tree.resolve()
    if (tree.is_symlink() or tree_resolved.parent != root.parent or tree_resolved == root
            or not tree.name.startswith(f"maestro-{task}-")
            or Path(git(tree, "rev-parse", "--show-toplevel")).resolve() != tree_resolved
            or (tree / git(tree, "rev-parse", "--git-common-dir")).resolve() != common
            or git(tree, "symbolic-ref", "HEAD") != "refs/heads/" + branch):
        raise ValueError("workspace identity changed")
    tip = git(tree, "rev-parse", "HEAD")
    dirty = bool(git(tree, "status", "--porcelain", "--ignored", "--untracked-files=all"))
    same_target = target == info["target"]
    merged = same_target and is_ancestor(root, tip, head)
    patch_merged = same_target and (merged or is_patch_merged(root, head, tip))
    info.update(head=tip, targetHead=head, dirtyOrIgnored=dirty, merged=merged,
                patchMerged=patch_merged, record=str(record))
    if action == "remove":
        git_dir = Path(git(tree, "rev-parse", "--absolute-git-dir"))
        if any((git_dir / marker).exists() for marker in
               ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer")):
            raise ValueError("preserving worktree with operation in progress")
        verified_squash = False
        if merged_commit:
            resolved_commit = git(root, "rev-parse", "--verify", f"{merged_commit}^{{commit}}")
            if not same_target or not is_ancestor(root, resolved_commit, head) or resolved_commit == info["base"]:
                raise ValueError("merged commit is not a new commit on target branch")
            verified_squash = True
            info["mergedCommit"] = resolved_commit
        if dirty or not (merged or patch_merged or verified_squash):
            raise ValueError("preserving dirty, ignored or unmerged work")
        git(root, "worktree", "remove", str(tree))
        info["removed"] = True
    return info


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["create", "status", "remove"])
    parser.add_argument("task")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--merged-commit", default=None,
                        help="Verified commit SHA on target branch when landed via squash merge")
    args = parser.parse_args()
    try:
        print(json.dumps(manage(args.root, args.task, args.action, merged_commit=args.merged_commit)))
    except (OSError, ValueError, KeyError) as error:
        sys.exit(f"Workspace check failed: {error}")
