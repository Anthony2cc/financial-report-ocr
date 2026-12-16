#!/usr/bin/env python3
"""Locate a Financial Report OCR app and forward the agent protocol."""
from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import json
import os
from pathlib import Path
import platform
import subprocess
import sys


PROTOCOL_MAJOR = 1
COMMANDS = ("check", "run", "inspect", "render-pages", "retry")


def _json_error(code: str, message: str, **extra) -> dict:
    result = {"schema": "financial_ocr.agent.v1", "status": "error", "code": code, "message": message}
    result.update(extra)
    return result


def emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def pointer_path(*, environ=None, system=None, home=None) -> Path:
    env = os.environ if environ is None else environ
    system = platform.system() if system is None else system
    home_path = Path.home() if home is None else Path(home)
    if system == "Darwin":
        return home_path / "Library" / "Application Support" / "FinancialReportOCR" / "install.json"
    if system == "Windows":
        local = env.get("LOCALAPPDATA")
        return Path(local) / "FinancialReportOCR" / "install.json" if local else home_path / "AppData" / "Local" / "FinancialReportOCR" / "install.json"
    config = env.get("XDG_CONFIG_HOME")
    return Path(config) / "financial-report-ocr" / "install.json" if config else home_path / ".config" / "financial-report-ocr" / "install.json"


def _valid_app(path: Path) -> bool:
    try:
        return (path.is_dir() and (path / "scripts" / "agent_runner.py").is_file()
                and (path / "报表模板.xls").is_file())
    except (OSError, RuntimeError, ValueError):
        return False


def _resolve_candidate(value: str | os.PathLike[str], *, base: Path | None = None) -> Path | None:
    """Resolve a user-supplied path without letting malformed paths escape JSON."""
    try:
        candidate = Path(value).expanduser()
        if base is not None and not candidate.is_absolute():
            candidate = base / candidate
        return candidate.resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def read_install_pointer(path: Path) -> Path | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict) or data.get("protocol_major") != PROTOCOL_MAJOR:
            return None
        root = data.get("app_root")
        if not isinstance(root, str) or not root:
            return None
        candidate = Path(root).expanduser()
        return candidate.resolve() if candidate.is_absolute() and _valid_app(candidate) else None
    except (OSError, ValueError, TypeError, RuntimeError):
        return None


def locate_app(explicit: str | os.PathLike[str] | None = None, *, environ=None, pointer: Path | None = None,
               package_file: Path | None = None) -> Path | None:
    env = os.environ if environ is None else environ
    if explicit:
        candidate = _resolve_candidate(explicit)
        return candidate if candidate is not None and _valid_app(candidate) else None
    configured = env.get("FINANCIAL_OCR_APP")
    if configured:
        candidate = _resolve_candidate(configured)
        if candidate is not None and _valid_app(candidate):
            return candidate
    file_path = _resolve_candidate(package_file or __file__)
    if file_path is None:
        return read_install_pointer(pointer or pointer_path(environ=env))
    parents = file_path.parents
    candidates = []
    if len(parents) > 3:
        candidates.append(parents[3] / "app")
    if len(parents) > 2:
        candidates.append(parents[2])
    if len(parents) > 3:
        candidates.append(parents[3])
    for candidate in candidates:
        if _valid_app(candidate):
            return candidate
    return read_install_pointer(pointer or pointer_path(environ=env))


def _absolute_option_paths(args: list[str], cwd: Path) -> list[str]:
    path_options = {"--pdf", "--output", "--overlay", "--page-config"}
    converted: list[str] = []
    index = 0
    while index < len(args):
        value = args[index]
        option, separator, attached = value.partition("=")
        if option in path_options and (separator or (index + 1 < len(args) and not args[index + 1].startswith("--"))):
            if not separator:
                converted.append(option)
                index += 1
                attached = args[index]
            resolved = _resolve_candidate(attached, base=cwd) if attached else None
            if resolved is None and option != "--pdf":
                raise ValueError("Invalid option path")
            value = (option + separator if separator else "") + str(resolved if resolved is not None else cwd / attached)
        converted.append(value)
        index += 1
    return converted


def _ensure_runtime(app_root: Path, *, install: bool) -> Path:
    if not (app_root / "bootstrap.py").is_file():
        raise RuntimeError("Missing app/bootstrap.py. Please restore the complete package.")
    sys.path.insert(0, str(app_root))
    try:
        from bootstrap import ensure_venv
        return ensure_venv(app_root, install=install, extras="web")
    finally:
        sys.path.pop(0)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--app-root", type=Path)
    parser.add_argument("--no-install", action="store_true")
    parser.add_argument("remainder", nargs=argparse.REMAINDER)
    return parser


def main(argv=None) -> int:
    try:
        with redirect_stdout(sys.stderr):
            parsed = build_parser().parse_args(argv)
    except SystemExit as exc:
        if not exc.code:
            emit({"schema": "financial_ocr.agent.v1", "status": "ok", "commands": COMMANDS})
            return 0
        emit(_json_error("USAGE", "Invalid launcher arguments", allowed=COMMANDS))
        return 1
    try:
        forwarded = _absolute_option_paths(parsed.remainder, Path.cwd())
    except Exception:
        emit(_json_error("INVALID_PATH", "无法解析输入路径，请检查路径中的用户目录、空字节或非法字符。"))
        return 1
    if not forwarded or forwarded[0] not in COMMANDS:
        emit(_json_error("USAGE", "A valid subcommand is required", allowed=COMMANDS))
        return 1
    try:
        app_root = locate_app(parsed.app_root)
    except (OSError, RuntimeError, ValueError):
        app_root = None
    if app_root is None:
        emit(_json_error("APP_NOT_FOUND", "Unable to locate an installed Financial Report OCR app"))
        return 1
    try:
        install = not (parsed.no_install or "--no-install" in forwarded or "--offline" in forwarded)
        with redirect_stdout(sys.stderr):
            python = _ensure_runtime(app_root, install=install)
    except Exception as exc:
        emit(_json_error("RUNTIME_UNAVAILABLE", str(exc), app_root=str(app_root)))
        return 1
    if parsed.no_install and forwarded[0] == "check" and "--no-install" not in forwarded:
        forwarded.append("--no-install")
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    command = [str(python), "-X", "utf8", "-m", "scripts.agent_runner", *forwarded]
    try:
        completed = subprocess.run(command, cwd=app_root, env=env)
    except OSError as exc:
        emit(_json_error("LAUNCH_FAILED", str(exc), app_root=str(app_root)))
        return 1
    return completed.returncode


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
