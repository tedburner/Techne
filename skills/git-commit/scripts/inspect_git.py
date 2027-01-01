#!/usr/bin/env python3
"""Inspect local changes with optional excerpts or run a remote push preflight."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

LIMIT = 2 * 1024 * 1024
OUTPUT_BUDGET = 10 * 1024
PRIVATE_ALWAYS = re.compile(r"(^|/)(\.env(?:\..*)?|id_rsa|id_ed25519|.*\.(?:pem|key|p12|pfx))$", re.I)
PRIVATE_CREDENTIAL_NAME = re.compile(r"(^|/).*(?:credential|service-account).*", re.I)
NON_SECRET_EXTS = {
    ".md", ".mdx", ".rst", ".adoc",
    ".py", ".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs",
    ".go", ".java", ".kt", ".kts", ".rs", ".rb", ".php",
    ".cs", ".cpp", ".cc", ".c", ".h", ".hpp", ".swift", ".vue", ".svelte",
}
TEST_DIR_NAMES = {"test", "tests", "__tests__", "spec", "specs", "fixture", "fixtures", "__fixtures__"}
TEST_FILE_RE = re.compile(
    r"(?:^test_|_test\.[^.]+$|\.(?:test|spec)\.[^.]+$|(?:Test|Tests|Spec)\.(?:java|kt|kts|cs|swift|go)$)",
)
HIGH_CONFIDENCE_RULES = {"token", "private_key", "connection", "sensitive-name"}
SECRET = re.compile(
    rb"""(?P<assignment>(?:password|passwd|secret|api[_-]?key|token|authorization|access[_-]?key(?:_id)?)["']?\s*[:=]\s*["'][^"'\s]{4,}["'])"""
    rb"|(?P<environment>^[ \t]*[A-Z0-9_]*(?:PASSWORD|PASSWD|SECRET|API_KEY|TOKEN|ACCESS_KEY[A-Z0-9_]*)[ \t]*=[ \t]*[^\s#\"']{6,})"
    rb"|(?P<token>\b(?:AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9_-]{16,})\b)"
    rb"|(?P<connection>://[^\s/:]+:[^\s/@]+@)|(?P<private_key>-----BEGIN [^-\n]*PRIVATE KEY-----)|(?P<bearer>Bearer\s+[A-Za-z0-9._~+/=-]{4,})", re.I | re.M)
NOISE = {".DS_Store", ".idea", ".vscode", "__pycache__", "Thumbs.db", ".zcode"}
LOCKFILES = {
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lockb",
    "go.sum", "Cargo.lock", "poetry.lock", "Pipfile.lock",
    "composer.lock", "Gemfile.lock", "uv.lock",
}
GITMOJI_RE = re.compile(r"^:[a-z0-9_+-]+:\s", re.I)
CONVENTIONAL_RE = re.compile(
    r"^(?:feat|fix|perf|refactor|revert|test|docs|ci|build|style|chore)(?:\([^)]+\))?!?:\s", re.I)


def git(*args, optional=False):
    proc = subprocess.run(["git", "--no-optional-locks", *args], stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE)
    if proc.returncode and not (optional and proc.returncode == 1):
        raise ValueError(f"git {args[0]} failed (exit {proc.returncode})")
    return proc.stdout


def is_sensitive_name(path):
    if PRIVATE_ALWAYS.search(path):
        return True
    if PRIVATE_CREDENTIAL_NAME.search(path):
        return Path(path).suffix.lower() not in NON_SECRET_EXTS
    return False


def is_test_path(path):
    parts = Path(path).parts
    if any(part.lower() in TEST_DIR_NAMES for part in parts[:-1]):
        return True
    return bool(TEST_FILE_RE.search(parts[-1])) if parts else False


def risk_confidence(path, rule):
    if rule in HIGH_CONFIDENCE_RULES:
        return "high"
    return "low" if is_test_path(path) else "high"


def secret_locations(data, path, source, new_file):
    """Compare index to HEAD and worktree to index. Never emit matched text."""
    if not SECRET.search(data):
        return
    ranges = []
    if not new_file:
        args = ["--cached"] if source == "index" else []
        patch = git("--literal-pathspecs", "diff", *args, "--no-color", "--no-ext-diff",
                    "--no-textconv", "-U0", "--", path)
        for hunk in re.finditer(rb"^@@ -[\d,]+ \+(\d+)(?:,(\d+))? @@", patch, re.M):
            start = int(hunk[1])
            ranges.append(range(start, start + int(hunk[2] or b"1")))
    line, offset = 1, 0
    for match in SECRET.finditer(data):
        line += data.count(b"\n", offset, match.start())
        offset = match.start()
        end = line + match[0].count(b"\n")
        added = new_file or any(r and line < r.stop and end >= r.start for r in ranges)
        rule = match.lastgroup
        yield {"path": path, "source": source, "line": line, "rule": rule,
               "confidence": risk_confidence(path, rule),
               "origin": "added" if added else "existing" if ranges else "unknown"}


def inspect(path, source, new_file, risks):
    staged = source == "index"
    file = Path(path)
    if is_sensitive_name(path):
        return "sensitive-name"
    if NOISE.intersection(file.parts):
        return "noise"
    try:
        if staged:
            if int(git("cat-file", "-s", ":" + path)) > LIMIT:
                return "large"
            data = git("cat-file", "blob", ":" + path)
        else:
            if file.is_symlink() or not file.is_file():
                return "special"
            with file.open("rb") as stream:
                data = stream.read(LIMIT + 1)
    except (OSError, ValueError):
        return "unreadable"
    if len(data) > LIMIT:
        return "large"
    if b"\0" in data:
        return "binary"
    before = len(risks)
    risks.extend(secret_locations(data, path, source, new_file))
    if len(risks) > before:
        return "possible-secret"
    return None


def changes(risks):
    fields = iter(git("status", "--porcelain=v1", "-zuall").split(b"\0"))
    for field in fields:
        if not field:
            continue
        xy, path = field[:2].decode(), os.fsdecode(field[3:])
        item = {"xy": xy, "path": path, "flags": {}}
        if set(xy) & {"R", "C"}:
            item["from"] = os.fsdecode(next(fields))
        if "U" in xy or xy in ("AA", "DD"):
            item["conflict"] = True
        else:
            for i, label in enumerate(("index", "worktree")):
                if xy[i] in " D" or (i == 0 and xy == "??"):
                    continue
                flag = inspect(path, label, xy[i] in "A?", risks)
                if flag == "sensitive-name":
                    risks.append({"path": path, "source": label, "rule": flag, "confidence": "high"})
                if flag:
                    item["flags"][label] = flag
        yield item


def tracking(branch, head):
    if not branch:
        return {"state": "detached"}
    if not head:
        return {"state": "unborn"}
    ref = "refs/heads/" + branch
    fmt = "%(refname)%00%(upstream)%00%(upstream:remotename)%00%(upstream:remoteref)"
    rows = git("for-each-ref", "--format=" + fmt, ref).decode().splitlines()
    tracked = next((row for row in rows if row.startswith(ref + "\0")), None)
    if not tracked:
        raise ValueError("Branch changed during inspection")
    _, upstream, remote, target = tracked.split("\0")
    if not upstream:
        configured = git("config", "--get", f"branch.{branch}.merge", optional=True)
        return {"state": "unresolved" if configured else "unset"}
    result = {"upstream": upstream, "remote": remote, "target": target}
    if not git("rev-parse", "--verify", "--quiet", upstream, optional=True):
        return dict(result, state="missing")
    behind, ahead = map(int, git("rev-list", "--left-right", "--count", upstream + "...HEAD").split())
    return dict(result, state="cached", ahead=ahead, behind=behind)


KEY = re.compile(r"(?<![A-Za-z0-9])([A-Za-z][A-Za-z0-9_]*-\d+)(?![A-Za-z0-9]|\.\d)")
PREFIX = re.compile(r"(?:(?:feat|fix|perf|refactor|revert|test|docs|ci|build|style|chore)"
                    r"(?:\(|:\s*|\s+))?[\[【(]?", re.I)


def issue_keys(text):
    return list(dict.fromkeys(m.upper() for m in KEY.findall(text)
                              if m.partition("-")[0].upper() not in
                              {"V", "VERSION", "RELEASE", "UTF", "ISO", "CVE", "RFC"}))


def recent_changes(head):
    if not head:
        return
    # An empty NUL-delimited field starts each header. Paths can contain newlines.
    raw = git("log", "--no-merges", "-20", "--no-color", "--no-show-signature",
              "--format=%x00%H%x00%ae%x00%s", "--name-only", "--no-renames", "-z", head, "--")
    fields = iter(raw.removesuffix(b"\0").split(b"\0")) if raw else iter(())
    marker = next(fields, None)
    while marker is not None:
        oid, author, subject = next(fields, None), next(fields, None), next(fields, None)
        if marker or not oid or author is None or subject is None:
            raise ValueError("Unexpected git log format")
        name = next(fields, None)
        paths = set()
        if name:
            name = name.removeprefix(b"\n")
        while name:
            paths.add(os.fsdecode(name))
            name = next(fields, None)
        marker = name
        yield oid.decode()[:12], author.lower(), subject.decode(errors="replace"), paths


def jira_scope(files, selected):
    if selected:
        unknown = set(selected) - {f["path"] for f in files}
        if unknown:
            raise ValueError("Expected changed paths relative to the repository root")
        return set(selected)
    staged = {f["path"] for f in files if f["xy"][0] not in " ?"}
    return staged or {f["path"] for f in files if not f["flags"]}


def jira_analysis(branch, head, scope):
    email = (os.environ.get("GIT_AUTHOR_EMAIL", "").encode() or
             git("config", "--get", "user.email", optional=True).strip()).lower()
    history, evidence = {}, {}
    sample = matches = recent5_matches = gitmoji_matches = conv_matches = 0
    for sample, (oid, author, subject, paths) in enumerate(recent_changes(head), 1):
        if GITMOJI_RE.match(subject):
            gitmoji_matches += 1
        elif CONVENTIONAL_RE.match(subject):
            conv_matches += 1
        keys = issue_keys(subject)
        history.update(dict.fromkeys(keys))
        # A mention in the middle of a title does not establish the format.
        first = KEY.search(subject)
        if not first or first[1].upper() not in keys or not PREFIX.fullmatch(subject[:first.start()]):
            continue
        matches += 1
        if sample <= 5:
            recent5_matches += 1
        if len(keys) != 1:
            continue
        key = keys[0]
        entry = evidence.setdefault(key, {"key": key, "count": 0, "latest": sample,
                                         "same_author": 0, "overlap": set(), "related": [],
                                         "recent_related": 0, "latest_commit": oid, "subjects": []})
        entry["count"] += 1
        if len(entry["subjects"]) < 3:
            entry["subjects"].append(subject)
        if email and author == email:
            entry["same_author"] += 1
        overlap = paths & scope
        if overlap:
            entry["overlap"].update(overlap)
            entry["related"].append(oid)
            if sample <= 5:
                entry["recent_related"] += 1

    ranked = sorted(evidence.values(), key=lambda e: (
        -len(e["overlap"]), -e["recent_related"], -len(e["related"]),
        -e["same_author"], -e["count"], e["latest"]))
    for entry in ranked:
        entry["overlap"] = sorted(entry["overlap"])
    # The agent must still verify the intent against the selected diff.
    lead = None
    if ranked and not issue_keys(branch):
        top = ranked[0]
        author_ok = (not email) or top["same_author"] > 0
        if (author_ok and top["recent_related"] >= 2 and len(top["overlap"]) * 2 >= len(scope)
                and not any(e["recent_related"] >= 2 for e in ranked[1:])):
            lead = top["key"]
    likely_jira = (sample >= 3 and matches * 10 >= sample * 7) or (sample >= 5 and recent5_matches >= 4)
    if likely_jira:
        detected_style = "jira"
    elif sample >= 3 and conv_matches * 10 >= sample * 6:
        detected_style = "conventional"
    elif sample >= 3 and gitmoji_matches * 10 >= sample * 6:
        detected_style = "gitmoji"
    else:
        detected_style = "unknown"
    return ({"branch": issue_keys(branch), "history": list(history)},
            {"sample": sample, "matching_titles": matches,
             "likely_jira": likely_jira, "detected_style": detected_style,
             "scope": sorted(scope), "ranked": ranked, "review_key": lead})


def diff_summary(files, scope, max_lines=120):
    staged_stat = git("diff", "--cached", "--stat", optional=True).decode(errors="replace").strip()
    worktree_stat = git("diff", "--stat", optional=True).decode(errors="replace").strip()
    by_path = {f["path"]: f for f in files}
    entries = []
    for path in sorted(scope):
        info = by_path.get(path)
        if not info:
            continue
        flags = info.get("flags", {})
        if info.get("conflict"):
            entries.append({"path": path, "skipped": "conflict"})
            continue
        if flags:
            entries.append({"path": path, "skipped": ",".join(sorted(set(flags.values())))})
            continue
        if Path(path).name in LOCKFILES:
            entries.append({"path": path, "skipped": "lockfile"})
            continue
        xy = info["xy"]
        staged = xy[0] not in " ?"
        if staged:
            raw = git("--literal-pathspecs", "diff", "--cached", "--no-color", "--unified=2", "--", path, optional=True)
            mode = "staged"
        elif xy == "??":
            try:
                raw = Path(path).read_bytes()
            except OSError:
                entries.append({"path": path, "skipped": "unreadable"})
                continue
            mode = "untracked"
        else:
            raw = git("--literal-pathspecs", "diff", "--no-color", "--unified=2", "--", path, optional=True)
            mode = "worktree"
        # Strip patch markers so anchored rules also catch removed assignments.
        if SECRET.search(raw) or (mode != "untracked" and SECRET.search(re.sub(rb"^[+ -]", b"", raw, flags=re.M))):
            entries.append({"path": path, "skipped": "possible-secret"})
            continue
        lines = raw.decode(errors="replace").splitlines()
        if mode != "untracked":
            # Paths and modes are already present. Spend the excerpt on the hunk.
            first = next((i for i, line in enumerate(lines) if line.startswith("@@ ")), 0)
            lines = lines[first:]
        excerpt = "\n".join(lines[:max_lines])
        clipped = len(lines) > max_lines or len(excerpt) > OUTPUT_BUDGET
        entry = {"path": path, "mode": mode, "lines": len(lines),
                 "excerpt": excerpt[:OUTPUT_BUDGET]}
        if clipped:
            entry["truncated"] = True
        entries.append(entry)
    return {"staged_stat": staged_stat, "worktree_stat": worktree_stat, "files": entries}


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "backslashreplace")


def fit_diff(result, budget=OUTPUT_BUDGET):
    """Budget the serialized JSON including escaping and newline. Preserve safety metadata."""
    if len(compact(result)) + 1 <= budget:
        return
    summary = result["diff_summary"]
    pending = []
    for entry in summary["files"]:
        if entry.get("excerpt"):
            pending.append((entry, entry["excerpt"], entry.get("truncated", False)))
            entry.update(excerpt="", truncated=True)
    remaining = budget - len(compact(result)) - 1
    if remaining < 0:
        # Avoid duplicating paths and status fields in very large scopes.
        summary["files"] = [e for e in summary["files"] if "skipped" in e]
        summary["inline_excerpts"] = True
        inventory = {f["path"]: f for f in result["files"]}
        pending = [(inventory[e["path"]], text, clipped) for e, text, clipped in pending]
        for entry, _, _ in pending:
            entry.update(excerpt="", truncated=True)
        remaining = budget - len(compact(result)) - 1
        if remaining < 0:
            for key in ("staged_stat", "worktree_stat"):
                summary[key] = summary[key].split("\n")[-1]
            summary["stats_shortened"] = True
            remaining = budget - len(compact(result)) - 1
        if remaining < 0:
            for entry, _, _ in pending:
                del entry["excerpt"], entry["truncated"]
            del summary["inline_excerpts"]
            summary["excerpts_omitted"] = len(pending)
            if len(compact(result)) + 1 > budget:
                result["over_budget"] = True
            return
    # Small excerpts release unused space to larger files.
    pending.sort(key=lambda item: len(compact(item[1])))
    for count, (entry, excerpt, clipped) in enumerate(pending):
        share = remaining // (len(pending) - count)
        lo, hi = 0, min(len(excerpt), share)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if len(compact(excerpt[:mid])) - 2 <= share:
                lo = mid
            else:
                hi = mid - 1
        entry["excerpt"] = excerpt[:lo]
        remaining -= len(compact(entry["excerpt"])) - 2
        if lo == len(excerpt) and not clipped:
            del entry["truncated"]


def scan_history(span):
    # Stream every patch, including changes reverted before the tip.
    cmd = ["git", "--no-optional-locks", "-c", "core.quotePath=false", "log", "--format=",
           "--root", "-m", "-p", "--no-renames", "--no-ext-diff", "--no-textconv",
           "--no-color", "--src-prefix=a/", "--dst-prefix=b/", "-U0", span]
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        risks = scan_diff_secrets(proc.stdout)
        if proc.wait():
            raise ValueError("git log failed during history scan")
        return risks


def scan_diff_secrets(lines):
    by_path = {}
    current_file = None
    for raw in lines:
        line = raw.rstrip(b"\r\n")
        if line.startswith(b"diff --git "):
            current_file = None
        if line.startswith(b"+++ b/"):
            current_file = os.fsdecode(line[6:])
            if is_sensitive_name(current_file):
                by_path[current_file] = {
                    "path": current_file, "reason": "sensitive-name",
                    "rule": "sensitive-name", "confidence": "high",
                }
        elif line.startswith(b"+") and not line.startswith(b"+++"):
            if not current_file:
                continue
            existing = by_path.get(current_file)
            if existing and existing["confidence"] == "high":
                continue
            for match in SECRET.finditer(line[1:]):
                rule = match.lastgroup
                conf = risk_confidence(current_file, rule)
                if not existing or conf == "high":
                    by_path[current_file] = {
                        "path": current_file, "reason": "possible-secret",
                        "rule": rule, "confidence": conf,
                    }
                    existing = by_path[current_file]
                    if conf == "high":
                        break
    return list(by_path.values())


def push_check(branch, head, track, preferred_remote=None):
    state = track["state"]
    if state in ("detached", "unborn", "unresolved"):
        return {"ready": False, "reason": state, "tracking": track}
    configured_tracking = state in ("cached", "missing")
    if configured_tracking:
        remote = track["remote"]
        target = track["target"]
    else:
        remotes = [r for r in git("remote").decode(errors="replace").splitlines() if r.strip()]
        if preferred_remote:
            if preferred_remote not in remotes:
                return {"ready": False, "reason": "unknown-remote", "remotes": remotes}
            remote = preferred_remote
        elif "origin" in remotes:
            remote = "origin"
        elif len(remotes) == 1:
            remote = remotes[0]
        else:
            return {"ready": False, "reason": "ambiguous-remote", "remotes": remotes}
        target = "refs/heads/" + branch

    ls_out = git("ls-remote", "--heads", remote, target).decode(errors="replace").strip()
    remote_exists = bool(ls_out)
    if configured_tracking and not remote_exists:
        return {"ready": False, "reason": "tracked-target-missing", "remote": remote, "target": target}

    if remote_exists:
        git("fetch", "--no-tags", remote, target)
        behind, ahead = map(int, git("rev-list", "--left-right", "--count", "FETCH_HEAD...HEAD").split())
        if behind > 0:
            return {"ready": False, "reason": "remote-ahead-or-diverged",
                    "remote": remote, "target": target, "ahead": ahead, "behind": behind}
        if ahead == 0:
            return {"ready": False, "reason": "up-to-date",
                    "remote": remote, "target": target, "ahead": 0, "behind": 0}
    span = f"FETCH_HEAD..{head}" if remote_exists else head
    if not remote_exists:
        ahead = int(git("rev-list", "--count", head))
    log_raw = git("log", "--no-color", "-n", "50", "--format=%h%x00%s", span).decode(errors="replace")
    commits = [{"hash": h, "subject": s} for line in log_raw.splitlines() if "\0" in line
               for h, s in [line.split("\0", 1)]]
    risks = scan_history(span)
    blocking = any(r["confidence"] == "high" for r in risks)
    reason = "secret-risk" if blocking else ("ok-with-warnings" if risks else "ok")
    return {"ready": not blocking, "reason": reason,
            "remote": remote, "target": target, "first_push": not remote_exists,
            "commits_truncated": ahead > len(commits), "ahead": ahead, "behind": 0, "commits": commits, "secret_risks": risks}


def merge_check(branch, head, source, target):
    """Inspect local branches only. Never move a ref or resolve conflicts."""
    report = {"source": source, "target": target, "head": head, "ready": False}
    if not head or branch != target or source == target:
        return dict(report, reason="wrong-target")
    git("check-ref-format", "refs/heads/" + source)
    tip = git("rev-parse", "--verify", f"refs/heads/{source}^{{commit}}").decode().strip()
    report["sourceHead"] = tip
    if git("status", "--porcelain", "--untracked-files=all"):
        return dict(report, reason="dirty")
    for marker in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer"):
        if Path(os.fsdecode(git("rev-parse", "--git-path", marker).strip())).exists():
            return dict(report, reason="operation-in-progress")
    behind, ahead = map(int, git("rev-list", "--left-right", "--count", f"{head}...{tip}").split())
    report.update(ahead=ahead, behind=behind)
    if not ahead or behind:
        return dict(report, reason="already-merged" if not ahead else "non-fast-forward")
    span = f"{head}..{tip}"
    risks = scan_history(span)
    report["secret_risks"] = risks
    if risks:
        return dict(report, reason="secret-risk")
    return dict(report, ready=True, reason="fast-forward")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=".")
    parser.add_argument("--path", action="append", help="Changed repo-relative path for Jira ranking (repeatable)")
    parser.add_argument("--with-diff", action="store_true",
                        help="Include diff stats and filtered/truncated diff excerpts for the selected scope")
    parser.add_argument("--max-diff-lines", type=int, default=120,
                        help="Max diff lines per file when --with-diff is set (default: 120)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--merge-check", nargs=2, metavar=("SOURCE", "TARGET"),
                      help="Check a local fast-forward into the current target branch")
    mode.add_argument("--push-check", action="store_true",
                        help="Run read-only remote push preflight (ls-remote, fetch, ahead/behind, secret scan)")
    parser.add_argument("--remote", default=None, help="Preferred remote for --push-check when upstream is unset")
    args = parser.parse_args()
    os.chdir(args.root)
    os.chdir(os.fsdecode(git("rev-parse", "--show-toplevel").rstrip(b"\r\n")))
    branch = git("symbolic-ref", "--quiet", "HEAD", optional=True).decode().strip().removeprefix("refs/heads/")
    head = git("rev-parse", "--verify", "--quiet", "HEAD", optional=True).decode().strip()
    if args.merge_check:
        report = merge_check(branch, head, *args.merge_check)
        sys.stdout.buffer.write(compact(report) + b"\n")
        return 0 if report["ready"] else 1
    track = tracking(branch, head)
    if args.push_check:
        report = push_check(branch, head, track, preferred_remote=args.remote)
        report["branch"] = branch
        report["head"] = head
        sys.stdout.buffer.write(compact(report) + b"\n")
        return 0 if report["ready"] else 1
    risks = []
    files = list(changes(risks))
    scope = jira_scope(files, args.path)
    candidates, analysis = jira_analysis(branch, head, scope)
    guides = [name for name in ("AGENTS.md", "CLAUDE.md") if Path(name).is_file()]
    result = {"branch": branch, "head": head, "tracking": track,
              "collected": ["status", "branch", "head", "tracking", "risks", "conflicts"],
              "repo_guides": guides, "risks": risks,
              "jira_candidates": candidates, "jira_analysis": analysis,
              "files": files, "conflicts": [f["path"] for f in files if f.get("conflict")]}
    if args.with_diff:
        result["collected"].append("diff_summary")
        result["diff_summary"] = diff_summary(files, scope, max_lines=max(1, args.max_diff_lines))
        fit_diff(result)
    sys.stdout.buffer.write(compact(result) + b"\n")
    return int(bool(result["conflicts"]))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError) as error:
        sys.exit(f"Inspection failed: {error}")
