#!/usr/bin/env python3
"""Install the financial-report-ocr skill and app pointer."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import sys
import tempfile


SKILL_NAME = "financial-report-ocr"
PROTOCOL_MAJOR = 1
TARGETS = ("claude", "codex", "cursor", "antigravity", "agents")
COPY_MARKER = ".financial-ocr-install"


def pointer_path(*, environ=None, system=None, home=None) -> Path:
    env = os.environ if environ is None else environ
    system = platform.system() if system is None else system
    home_path = Path.home() if home is None else Path(home)
    if system == "Darwin":
        return home_path / "Library" / "Application Support" / "FinancialReportOCR" / "install.json"
    if system == "Windows":
        base = env.get("LOCALAPPDATA")
        return (Path(base) if base else home_path / "AppData" / "Local") / "FinancialReportOCR" / "install.json"
    base = env.get("XDG_CONFIG_HOME")
    return (Path(base) if base else home_path / ".config") / "financial-report-ocr" / "install.json"


def target_root(target: str, *, home=None, environ=None) -> Path:
    home_path = Path.home() if home is None else Path(home)
    mapping = {
        "claude": home_path / ".claude" / "skills",
        "codex": home_path / ".codex" / "skills",
        "cursor": home_path / ".cursor" / "skills",
        "antigravity": home_path / ".gemini" / "antigravity" / "skills",
        "agents": home_path / ".agents" / "skills",
    }
    try:
        return mapping[target]
    except KeyError:
        raise ValueError(f"Unsupported target: {target}") from None


def _destinations(target, home):
    return [target_root(name, home=home) / SKILL_NAME for name in (TARGETS if target == "all" else [target])]


def _remove_install(path: Path) -> None:
    if path.is_symlink():
        skill = path / "SKILL.md"
        if not path.exists() or (skill.is_file() and f"name: {SKILL_NAME}" in skill.read_text(encoding="utf-8-sig")):
            path.unlink()
            return
    elif (path / COPY_MARKER).is_file():
        shutil.rmtree(path)
        return
    if path.exists():
        raise ValueError(f"检测到同名的非托管目录，已保留原文件：{path}")


def _copy_skill(source, destination):
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))
    (destination / COPY_MARKER).write_text(SKILL_NAME + "\n", encoding="utf-8")


def install_skill(source: Path, *, target: str = "all", mode: str = "link", home=None, environ=None,
                  app_root: Path | None = None) -> list[Path]:
    source = source.resolve()
    if not (source / "SKILL.md").is_file():
        raise FileNotFoundError(f"Skill source is missing SKILL.md: {source}")
    if mode not in {"link", "copy"}:
        raise ValueError("mode must be link or copy")
    if app_root is not None and not all((Path(app_root) / name).is_file() for name in ("报表模板.xls", "scripts/agent_runner.py")):
        raise ValueError("应用目录不完整，请指定包含报表模板.xls 和 scripts/agent_runner.py 的目录。")
    installed: list[Path] = []
    for destination in _destinations(target, home):
        if not destination.is_symlink() and destination.resolve() == source:
            raise ValueError("技能源目录与安装目录相同，已保留原文件。")
        destination.parent.mkdir(parents=True, exist_ok=True)
        _remove_install(destination)
        if mode == "link":
            try:
                destination.symlink_to(source, target_is_directory=True)
            except OSError:
                _copy_skill(source, destination)
        else:
            _copy_skill(source, destination)
        installed.append(destination)
    if app_root is not None:
        pointer = pointer_path(environ=environ, home=home)
        pointer.parent.mkdir(parents=True, exist_ok=True)
        data = {"app_root": str(Path(app_root).resolve()), "protocol_major": PROTOCOL_MAJOR}
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=pointer.parent, delete=False) as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
        os.replace(stream.name, pointer)
    return installed


def uninstall_skill(*, target: str = "all", home=None, environ=None) -> list[Path]:
    removed: list[Path] = []
    for destination in _destinations(target, home):
        if destination.exists() or destination.is_symlink():
            _remove_install(destination)
            removed.append(destination)
    if removed and not any(item.exists() or item.is_symlink() for item in _destinations("all", home)):
        pointer_path(environ=environ, home=home).unlink(missing_ok=True)
    return removed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parent / "skills" / "financial-report-ocr")
    parser.add_argument("--app-root", type=Path)
    parser.add_argument("--target", choices=[*TARGETS, "all"])
    parser.add_argument("--mode", choices=["link", "copy"])
    parser.add_argument("--uninstall", action="store_true")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if not args.target and sys.stdin.isatty():
            args.target = input("选择目标（claude / codex / cursor / antigravity / agents / all，默认 all）：").strip()
            if not args.uninstall and not args.mode:
                args.mode = input("安装方式（link / copy，默认 link）：").strip()
        args.target = args.target or "all"
        if args.uninstall:
            paths = uninstall_skill(target=args.target)
            for path in paths:
                print(f"已卸载 {path}")
        else:
            app_root = args.app_root
            if app_root is None:
                bundled_app = Path(__file__).resolve().parent / "app"
                app_root = bundled_app if (bundled_app / "scripts" / "agent_runner.py").is_file() else Path(__file__).resolve().parent
            paths = install_skill(args.source, target=args.target, mode=args.mode or "link", app_root=app_root)
            for path in paths:
                print(f"已安装（{'链接' if path.is_symlink() else '复制'}）{path}")
    except (OSError, ValueError, EOFError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
