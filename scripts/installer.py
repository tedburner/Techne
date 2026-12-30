#!/usr/bin/env python3
"""Install Techne components from a checkout or unpacked distribution."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
from harness import CLIENTS, Harness
from install_plan import MANIFEST, VERSION, Plan, available, rule_name


class Arguments(argparse.ArgumentParser):
    def error(self, message):
        if "--json" in sys.argv:
            print(json.dumps({"error": message}, ensure_ascii=False))
            self.exit(2)
        super().error(message)


def parser():
    p = Arguments(description="Techne 跨客户端安装器", allow_abbrev=False)
    mode = p.add_mutually_exclusive_group()
    for flag, help_text in (("detect", "检测客户端"), ("status", "检查托管项目"),
                            ("update", "更新已托管项目"), ("uninstall", "卸载已托管项目")):
        mode.add_argument("--" + flag, dest="mode", action="store_const", const=flag, help=help_text)
    p.set_defaults(mode="install")
    p.add_argument("--harness", nargs="+", metavar="CLIENT", help="claude codex antigravity 或 all")
    p.add_argument("--skills", nargs="+", metavar="SKILL", help="技能名或 all")
    p.add_argument("--rules", nargs="*", metavar="RULE", help="只指定开关时选全部规则")
    p.add_argument("--hooks", nargs="*", metavar="CLIENT", help="为所选客户端或其中一部分配置 session-ref")
    p.add_argument("--dry-run", action="store_true", help="只显示预览")
    p.add_argument("--yes", "-y", action="store_true", help="确认执行预览范围内的写入")
    p.add_argument("--json", action="store_true", help="输出 JSON，无交互")
    return p


def select(values, choices, label, all_values=None):
    if values is None:
        return []
    values = list(dict.fromkeys(values))
    if not values or values == ["all"]:
        return list(choices if all_values is None else all_values)
    unknown = set(values) - set(choices)
    if unknown:
        raise ValueError(f"{label} 选项无效 {', '.join(sorted(unknown))}")
    return values


def clients(values):
    aliases = {"claude-code": "claude", "codex-cli": "codex", "codex-desktop": "codex"}
    return [aliases.get(value, value) for value in values] if values else values


def choose(label, names, default=""):
    print(label, "  ".join(f"{i}. {name}" for i, name in enumerate(names, 1)))
    answer = input(f"编号或名称用空格分隔，all 全选，- 跳过 [回车 {default or '跳过'}] ").strip() or default
    if answer == "-":
        return None
    return [names[int(word)-1] if word.isdigit() and 1 <= int(word) <= len(names) else word
            for word in answer.replace(",", " ").split()] or None


def configure(args, available_clients, detected, skills, rules):
    if args.json or args.dry_run or args.yes or not sys.stdin.isatty():
        raise ValueError("请用 --harness 指定客户端，或使用 --detect 查看可用客户端")
    print("Techne", VERSION, " · 检测到", ", ".join(detected) or "无")
    args.harness = choose("安装目标（all 仅选已检测到的客户端）", list(available_clients), "all" if detected else "")
    if not args.harness:
        raise ValueError("未选择客户端")
    selected = select(clients(args.harness), available_clients, "客户端", detected)
    if args.skills is None and args.rules is None and args.hooks is None:
        args.skills = choose("技能", skills, "all")
        args.rules = choose("常驻规则", rules)
        args.hooks = choose("自动引用 Hook（需要 session-ref）", selected)
        if not any((args.skills, args.rules, args.hooks)):
            raise ValueError("未选择安装内容")


def build_plan(args, plan, targets, skills, rules):
    filtered = any(v is not None for v in (args.skills, args.rules, args.hooks))
    requested_rules = [rule_name(n) for n in args.rules] if args.rules is not None else None
    if args.mode == "install":
        chosen_skills = select(args.skills if filtered else ["all"], skills, "技能")
        chosen_rules = select(requested_rules, rules, "规则")
        chosen_hooks = select(clients(args.hooks), targets, "Hook 客户端")
        for client in targets.values():
            for name in chosen_skills:
                plan.manage(client, "skill", name, args.mode)
            for name in chosen_rules:
                plan.manage(client, "rule", name, args.mode)
            if client.name in chosen_hooks:
                plan.manage(client, "hook", "session-ref", args.mode)
        return

    entries = [key.split("/") for key in plan.original]
    known_skills = sorted(set(skills) | {n for _, kind, n in entries if kind == "skill"})
    known_rules = sorted(set(rules) | {rule_name(n) for _, kind, n in entries if kind == "rule"})
    scopes = {
        "skill": select(args.skills, known_skills, "技能"),
        "rule": select(requested_rules, known_rules, "规则"),
        "hook": select(clients(args.hooks), targets, "Hook 客户端"),
    }
    # Remove appended rule blocks from the end so the first block can also
    # remove its separator when the original AGENTS.md had no final newline.
    if args.mode == "uninstall":
        entries.reverse()
    for client, kind, name in entries:
        if client not in targets:
            continue
        target = rule_name(name) if kind == "rule" else name
        selected = (client if kind == "hook" else target) in scopes[kind]
        if args.mode == "uninstall" and kind == "hook" and name in scopes["skill"]:
            # Installing a private copy later does not retarget an existing shared hook.
            skill = plan.original.get(f"{client}/skill/{name}")
            script = Path(plan.original[f"{client}/hook/{name}"]["script"])
            if skill and script == Path(skill["path"]) / "scripts/session_ref.py":
                selected = True
        if not filtered or selected:
            plan.manage(targets[client], kind, target if args.mode == "update" else name, args.mode)


def show(result, as_json):
    if as_json:
        print(json.dumps(result, ensure_ascii=False))
        return
    print("Techne", VERSION, "·", result["mode"])
    for item in result.get("clients", []):
        print(item["client"], "已检测" if item["detected"] else "未检测", item["skills"])
    if "clients" in result:
        print("可选技能", ", ".join(result["skills"]))
        print("可选规则", ", ".join(result["rules"]))
    for action in result.get("actions", []):
        if "previous_item" in action:
            print("    旧规则", action["previous_item"], action["previous_path"])
        print(f"  {action['action']:10} {action['item']} → {action['path']}",
              action.get("version") or "", action.get("reason", ""))
        if "script" in action:
            print("    Hook 脚本", action["script"])
    for note in result.get("notes", []):
        print(note)
    print(result.get("message", ""))


def run(args):
    catalog = {c: Harness(c) for c in CLIENTS}
    inventory = [c.info() for c in catalog.values()]
    detected = [item["client"] for item in inventory if item["detected"]]
    skills, rules = available()
    result = dict(mode=args.mode, version=VERSION, manifest=str(MANIFEST))
    if args.mode == "detect":
        show(dict(result, clients=inventory, skills=skills, rules=rules), args.json)
        return 0
    plan = Plan()
    if args.mode == "install" and not args.harness:
        configure(args, catalog, detected, skills, rules)
    defaults = detected if args.mode == "install" else list(catalog)
    selected = select(clients(args.harness) or ["all"], catalog, "客户端", defaults)
    if not selected:
        raise ValueError("未检测到客户端，请显式指定 --harness")
    targets = {name: catalog[name] for name in selected}
    build_plan(args, plan, targets, skills, rules)
    plan.check_dependencies()
    actions = plan.actions
    notes = []
    if any(a["item"].startswith("codex/skill/") for a in actions):
        notes.append("Antigravity 也可读取 ~/.agents/skills/ 下的 Codex 技能。")
    if args.mode in ("install", "update"):
        if any(a["item"] == "codex/hook/session-ref" for a in actions):
            notes.append("安装后请在 Codex /hooks 中审核并信任 Hook。")
        if any(a["item"].endswith("/skill/s3-upload") for a in actions):
            notes.append("使用 s3-upload 前请按需安装其 requirements.txt。")
    result.update(actions=actions, notes=notes, applied=False, dry_run=args.dry_run)
    if args.mode == "status":
        result["message"] = "以上为托管项目。" if actions else "未找到匹配的托管项目。"
    elif plan.blocked:
        result["message"] = "存在冲突，本次未写入任何项目。"
    elif args.dry_run or not actions:
        result["message"] = "仅预览，未写入。" if actions else "未找到匹配的托管项目。"
    elif not args.yes and (args.json or not sys.stdin.isatty()):
        show(dict(result, message="请先预览并确认，再传入 --yes 执行。"), args.json)
        return 2
    else:
        if not args.yes:
            show(result, False)
            if input("确认执行以上操作？[y/N] ").strip().lower() not in ("y", "yes"):
                print("已取消，未写入。")
                return 0
        plan.apply()
        result.update(applied=True, message="已完成并核对写入结果。")
    show(result, args.json)
    return 1 if plan.blocked and args.mode != "status" else 0


def main():
    args = parser().parse_args()
    try:
        return run(args)
    except (KeyboardInterrupt, EOFError):
        return 130
    except (OSError, ValueError, TypeError, KeyError) as exc:
        show({"mode": args.mode, "error": str(exc), "message": str(exc)}, args.json)
        return 1 if isinstance(exc, OSError) else 2


if __name__ == "__main__":
    raise SystemExit(main())
