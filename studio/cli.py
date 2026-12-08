"""Studio 命令行：初始化、校验、回放、导出与本地服务。"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from studio.project import StudioProject, load_project, save_project
from studio.engine import open_runtime
from studio.templates import make_template, template_names


def build_parser() -> argparse.ArgumentParser:
    """创建命令行解析器。"""
    parser = argparse.ArgumentParser(
        prog="python -m studio",
        description="独立的 NPC 项目工作台，不修改现有框架文件。",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    init_parser = subparsers.add_parser("init", help="从模板创建项目")
    init_parser.add_argument("path", help="项目文件或目录")
    init_parser.add_argument("--template", choices=template_names(), default="game")
    init_parser.add_argument("--force", action="store_true", help="覆盖已有项目")
    check_parser = subparsers.add_parser("check", help="校验项目配置")
    check_parser.add_argument("path", help="项目文件或目录")
    run_parser = subparsers.add_parser("run", help="启动并回放项目脚本")
    run_parser.add_argument("path", help="项目文件或目录")
    run_parser.add_argument(
        "--save-dir", help="角色历史与检查点目录（SQLite WAL）"
    )
    run_parser.add_argument("--export", help="导出空闲点状态 JSON")
    serve_parser = subparsers.add_parser("serve", help="启动本地网页工作台")
    serve_parser.add_argument("path", help="项目文件或目录")
    serve_parser.add_argument("--host", default="127.0.0.1")
    serve_parser.add_argument("--port", type=int, default=8765)
    serve_parser.add_argument(
        "--save-dir", help="角色历史与检查点目录（SQLite WAL）"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """执行命令行并返回进程退出码。"""
    _configure_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            _init(args)
        elif args.command == "check":
            _check(args.path)
        elif args.command == "run":
            asyncio.run(_run(args))
        elif args.command == "serve":
            from studio.server import serve

            asyncio.run(
                serve(
                    args.path,
                    host=args.host,
                    port=args.port,
                    save_dir=args.save_dir,
                )
            )
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"studio: {exc}", file=sys.stderr)
        return 2
    return 0


def _configure_utf8() -> None:
    """在 Windows 控制台尽可能切换为 UTF-8。"""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except (OSError, ValueError):
                pass


def _init(args: argparse.Namespace) -> None:
    """写入模板项目，默认拒绝覆盖。"""
    target = Path(args.path)
    if target.is_dir() or target.suffix.lower() != ".json":
        target = target / "project.json"
    if target.exists() and not args.force:
        raise ValueError(f"项目已存在，使用 --force 才能覆盖: {target}")
    project = StudioProject.from_dict(make_template(args.template))
    save_project(project, target)
    print(f"已创建项目: {target}")
    print(f"下一步: python -m studio serve {target}")


def _check(path: str) -> None:
    """加载项目并输出摘要。"""
    project = load_project(path)
    print(
        json.dumps(
            {
                "name": project.name,
                "mode": project.mode,
                "profile": project.profile,
                "roles": [role.id for role in project.roles],
                "channels": len(project.channels),
                "facts": len(project.facts),
                "scenes": [scene.id for scene in project.scenes],
                "script_steps": len(project.script),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


async def _run(args: argparse.Namespace) -> None:
    """回放脚本并输出提交与动作摘要。"""
    runtime = open_runtime(args.path, save_dir=args.save_dir)
    try:
        await runtime.start()
        submissions = await runtime.run_script()
        for submission in submissions:
            record = submission["submission"]
            print(
                f"[{record['status']}] {record['audience']}: "
                f"{record['text']} ({record['output_count']} outputs)"
            )
        snapshot = runtime.snapshot()
        for output in snapshot["outputs"]:
            print(f"{output['role_id']} -> {output['text'] or output['action_type']}")
        if args.export:
            _write_json(args.export, await runtime.export_state())
            print(f"已导出状态: {args.export}")
    finally:
        await runtime.stop()


def _write_json(path: str, data: dict[str, Any]) -> None:
    """写入 UTF-8 JSON 文件。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
