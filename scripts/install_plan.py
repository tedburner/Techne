"""Plan first, verify ownership, then apply atomic file replacements."""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import stat
import tempfile

from harness import CLIENTS, ROOT, block_markers, digest, edit_block, edit_hooks, encode
from package_skills import is_excluded

VERSION = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
MANIFEST = Path.home() / ".techne/manifest.json"
NAME = re.compile(r"[a-z0-9][a-z0-9-]*")
OLD_ROUTING = "my-skills-routing"
ROUTING = "skill-routing"


def rule_name(name):
    return ROUTING if name == OLD_ROUTING else name


def read(path):
    if path.is_symlink():
        raise ValueError(f"保留软链接 {path}")
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise ValueError(f"目标不是常规文件 {path}")
        return path.read_bytes()
    except FileNotFoundError:
        return None


def check_path(path, base):
    """A managed subdirectory must not redirect writes through a link/junction."""
    relative = path.relative_to(base)
    if path.resolve() != base.resolve() / relative:
        raise ValueError(f"目标指向其他位置 {path}")


def replace(path, data):
    if data is None:
        path.unlink()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(tmp.name)
    try:
        with tmp:
            tmp.write(data)
        if path.exists():
            temp.chmod(stat.S_IMODE(path.stat().st_mode))
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def install_lock():
    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    lock = MANIFEST.with_suffix(".lock")
    try:
        lock.touch(exist_ok=False)
    except FileExistsError:
        raise ValueError(f"存在安装锁，确认没有其他安装进程后再检查 {lock}")
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


def available():
    skills = sorted(p.parent.name for p in (ROOT / "skills").glob("*/SKILL.md")
                    if NAME.fullmatch(p.parent.name))
    rules = sorted(p.stem for p in (ROOT / "rules").glob("*.md") if NAME.fullmatch(p.stem))
    return skills, rules


def sources(name):
    folder = ROOT / "skills" / name
    result = {}

    def fail(exc):
        raise exc

    check_path(folder, ROOT / "skills")
    for directory, dirs, files in os.walk(folder, onerror=fail):
        for name_in_dir in dirs[:] + files:
            file = Path(directory) / name_in_dir
            if is_excluded(file.relative_to(ROOT).as_posix()):
                if name_in_dir in dirs:
                    dirs.remove(name_in_dir)
                continue
            if file.is_symlink() or getattr(file, "is_junction", lambda: False)():
                raise ValueError(f"技能中存在链接 {file}")
            if name_in_dir in dirs:
                continue
            result[file.relative_to(folder).as_posix()] = file.read_bytes()
    if "SKILL.md" not in result:
        raise ValueError(f"缺少技能 {name}")
    return result


def load_manifest(raw):
    if raw is None:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("format") != 1 or not isinstance(data.get("items"), dict):
        raise ValueError("安装记录格式不受支持")
    for key, entry in data["items"].items():
        parts = key.split("/")
        if (len(parts) != 3 or parts[0] not in CLIENTS or parts[1] not in ("skill", "rule", "hook")
                or not NAME.fullmatch(parts[2]) or not isinstance(entry, dict)
                or (parts[1] == "hook" and parts[2] != "session-ref")):
            raise ValueError("安装记录包含无效项目")
        if not isinstance(entry.get("path"), str) or not isinstance(entry.get("version"), str):
            raise ValueError("安装记录缺少路径或版本号")
        if parts[1] == "skill":
            files = entry.get("files")
            if not isinstance(files, dict) or "SKILL.md" not in files:
                raise ValueError("安装记录缺少文件清单")
        if entry.get("prefix", "") not in ("", "\n", "\r\n"):
            raise ValueError("规则记录中的换行符无效")
    return data["items"]


class Plan:
    def __init__(self):
        self.before = {}
        self.after = {}
        self.original = load_manifest(self.get(MANIFEST))
        self.items = deepcopy(self.original)
        self.actions = []
        self.cleanup = set()
        self.owners = {}
        self.blocked = False
        self.paths = {}

    def get(self, path):
        if path not in self.before:
            self.before[path] = read(path)
        return self.after.get(path, self.before[path])

    def _hook_script(self, client, prior, mode):
        if mode == "uninstall":
            return None
        candidates = [root / "session-ref/scripts/session_ref.py" for root in client.roots]
        if mode == "status":
            script = Path(prior["script"])
            if script not in candidates or self.get(script) is None:
                raise ValueError("Hook 脚本路径变化或文件缺失")
        else:
            script = next((path for path in candidates if self.get(path) is not None), None)
            if script is None:
                raise ValueError("请先安装 session-ref 或同时选择 --skills session-ref")
        if any(ch in str(script) for ch in ('"', '\n', '\r', chr(96), '$')):
            raise ValueError("Hook 脚本路径含命令解释器特殊字符")
        return script

    def _check_routing(self, client, old, prior, legacy):
        """Protect both names, including untracked installations of the old rule."""
        previous = client.rule_path(OLD_ROUTING)
        if legacy and (prior or legacy["path"] != str(previous)):
            raise ValueError("新旧路由规则记录并存或旧规则路径已变化")
        if client.name == "codex":
            if not legacy and any(marker in (old or b"") for marker in block_markers(OLD_ROUTING)):
                raise ValueError(f"已有未托管规则 {OLD_ROUTING}")
            return
        check_path(previous, client.config)
        self.paths[previous] = client.config
        previous_data = self.get(previous)
        if not legacy:
            if previous_data is not None:
                raise ValueError(f"已有未托管规则 {previous}")
            return
        if previous_data is None or digest(previous_data) != legacy["hash"]:
            raise ValueError(f"旧规则已修改或缺失 {previous}")
        if old is not None:
            raise ValueError(f"新规则文件已存在 {ROUTING}")

    def _rule(self, client, name, old, prior, mode, legacy):
        source = (ROOT / "rules" / (name + ".md")).read_bytes() if mode in ("install", "update") else None
        if name == ROUTING and source is not None:
            self._check_routing(client, old, prior, legacy)
        if client.name == "codex":
            return edit_block(old, name, source, legacy or prior, previous_name=OLD_ROUTING if legacy else None)
        if prior and digest(old) != prior["hash"]:
            raise ValueError("规则文件已修改或缺失")
        if old is not None and not prior:
            raise ValueError("已有未托管的规则文件")
        return source, dict(hash=digest(source))

    def manage(self, client, kind, name, mode):
        key = f"{client.name}/{kind}/{name}"
        prior = self.original.get(key)
        legacy_key = f"{client.name}/rule/{OLD_ROUTING}"
        legacy = None
        if kind == "rule" and name == ROUTING and mode in ("install", "update"):
            legacy = self.original.get(legacy_key)
        if not prior and mode != "install" and not legacy:
            return
        if kind == "skill":
            path = client.skills / name
        elif kind == "rule":
            path = client.rule_path(name)
        else:
            path = client.hook
        action = dict(item=key, path=str(path), version=(legacy or prior or {}).get("version"))
        if legacy:
            action.update(previous_item=legacy_key, previous_path=legacy["path"])
        self.actions.append(action)
        try:
            if prior and str(path) != prior["path"]:
                raise ValueError(f"配置目录已变化，原路径为 {prior['path']}")
            owner = self.owners.setdefault(path, client.name)
            if owner != client.name:
                raise ValueError("多个客户端指向同一位置")
            removing = mode == "uninstall"
            status = mode == "status"
            if kind == "skill":
                entry = self.skill(path, name, prior, mode)
                action["files"] = len((prior if removing or status else entry)["files"])
            else:
                old = self.get(path)
                if kind == "hook":
                    script = self._hook_script(client, prior, mode)
                    new, entry = edit_hooks(client, old, script, prior)
                    if not removing:
                        action["script"] = str(script)
                else:
                    new, entry = self._rule(client, name, old, prior, mode, legacy)
                if not status and old != new:
                    self.after[path] = new
            if status:
                action["action"] = "installed"
            elif removing:
                self.items.pop(key)
                action["action"] = "remove"
            else:
                entry.update(path=str(path), version=VERSION)
                if legacy:
                    if client.name != "codex":
                        self.after[client.rule_path(OLD_ROUTING)] = None
                    # Preserve block order for reverse-order uninstall in AGENTS.md.
                    self.items = {key if k == legacy_key else k: v for k, v in self.items.items()}
                    action["action"] = "migrate"
                else:
                    action["action"] = "install" if not prior else ("keep" if entry == prior else "update")
                self.items[key] = entry
        except (ValueError, OSError, KeyError, TypeError) as exc:
            self.blocked = True
            action.update(action="modified" if mode == "status" else "conflict", reason=str(exc))

    def skill(self, folder, name, prior, mode):
        check_path(folder, folder.parent)
        if not prior and folder.exists():
            raise ValueError("已有同名目录，保留未托管的技能")
        existing = prior["files"] if prior else {}
        wanted = sources(name) if mode in ("install", "update") else {}
        for rel in sorted(existing.keys() | wanted.keys()):
            if not rel or ".." in Path(rel).parts or Path(rel).is_absolute() or "\\" in rel or ":" in rel:
                raise ValueError("无效的安装记录路径")
            dest = folder / rel
            if dest.relative_to(folder).as_posix() != rel:
                raise ValueError("安装记录路径不规范")
            check_path(dest, folder)
            self.paths[dest] = folder.parent
            old = self.get(dest)
            if digest(old) != existing.get(rel):
                raise ValueError(f"文件已修改、缺失或与新增文件冲突 {rel}")
            if mode == "status":
                continue
            new = wanted.get(rel)
            if new != old:
                self.after[dest] = new
                if new is None:
                    parent = dest.parent
                    while parent != folder.parent:
                        self.cleanup.add(parent)
                        parent = parent.parent
        return {"files": {rel: digest(raw) for rel, raw in wanted.items()}}

    def check_dependencies(self):
        for key, record in self.items.items():
            if "/hook/" in key and self.after.get(Path(record["script"]), True) is None:
                self.blocked = True
                self.actions.append(dict(item=key, path=record["path"], action="conflict",
                                         reason="仍有其他客户端的 Hook 依赖此脚本，请先卸载对应 Hook"))

    def apply(self):
        if self.blocked:
            raise ValueError("存在冲突，未写入")
        if self.items != self.original:
            self.after[MANIFEST] = encode({"format": 1, "items": self.items})
        if not self.after:
            return
        with install_lock():
            for path, old in self.before.items():
                if path in self.paths:
                    check_path(path, self.paths[path])
                if read(path) != old:
                    raise ValueError(f"预览后文件发生变化，请重新检查 {path}")
            written = []
            created = set()
            try:
                for path, data in self.after.items():
                    for parent in path.parents:
                        if parent.exists():
                            break
                        created.add(parent)
                    replace(path, data)
                    written.append(path)
                for path, data in self.after.items():
                    if read(path) != data:
                        raise ValueError(f"写入后核对失败 {path}")
            except BaseException:
                for path in reversed(written):
                    if read(path) == self.after[path]:
                        replace(path, self.before[path])
                self.remove_empty(created)
                raise
            self.remove_empty(self.cleanup)

    @staticmethod
    def remove_empty(dirs):
        for folder in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
            try:
                folder.rmdir()
            except OSError:
                pass  # preserve any user-created files
