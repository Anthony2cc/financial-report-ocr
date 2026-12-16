#!/usr/bin/env python3
"""Build and audit the portable, allowlisted Financial Report OCR ZIP."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile
import zipfile


REPO_ROOT = Path(__file__).resolve().parents[1]
DIST_NAME = "财报OCR工具包"
TEMPLATE_NAME = "报表模板.xls"
EXCLUDED_PARTS = {".git", ".claude", ".venv", "output", "cache", "tmp", "__pycache__", "node_modules"}
ALLOWED_ROOT_FILES = {".env.example", "bootstrap.py", "pyproject.toml", "requirements.lock.txt", "start_web.py"}
ALLOWED_SCRIPT_FILES = {"scripts/__init__.py", "scripts/self_evolve.py", "scripts/agent_runner.py"}
ALLOWED_RULE_FILES = {'rules/accounting_rules.json', 'rules/cas_mapping.json', 'rules/subject_sequences.json',
                      'rules/digit_transposition_rules.json', 'rules/glyph_rules.json'}
APP_RESOURCES = {'src/vision_probe.swift', 'src/tessdata/LICENSE', 'src/tessdata/README.txt',
                 'src/tessdata/chi_sim.traineddata', 'src/tessdata/eng.traineddata'}
NEW_RUNTIME_FILES = {'src/runtime_config.py', 'scripts/agent_runner.py', 'bootstrap.py', '.env.example'}
SKILL_FILES = ('SKILL.md', 'references/commands.md', 'references/review.md', 'scripts/launch.py')
ROOT_FILES = {'README.md', 'install_skill.py', 'start_web.sh', 'start_web.cmd'}
SECRET_PATTERNS = (
    re.compile(r'''(?im)\b(?:MINERU_(?:API_)?TOKEN|FINANCIAL_WEB_PASSWORD)["']?[ \t]*[:=][ \t]*["']?[^\s#'"{}]+'''),
    re.compile(r'''(?i)\b(?:token|api_key)["']?[ \t]*[:=][ \t]*["'][^\s'"{}]+["']'''),
    re.compile(r"(?i)Bearer\s+[A-Za-z0-9._-]{24,}"),
    re.compile(r'\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+'),
    re.compile(r'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----'),
)


def _template_sha(repo_root: Path = REPO_ROOT) -> str:
    source = (repo_root / "src" / "biff8_writer.py").read_text(encoding="utf-8")
    match = re.search(r'''^TEMPLATE_SHA256\s*=\s*['"]([0-9a-f]{64})['"]''', source, re.MULTILINE)
    if not match:
        raise RuntimeError("Could not read TEMPLATE_SHA256 from src/biff8_writer.py")
    return match.group(1)


def _version(repo_root: Path = REPO_ROOT) -> str:
    source = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^version\s*=\s*"([^"]+)"', source, re.MULTILINE)
    if not match:
        raise RuntimeError("Could not read project version from pyproject.toml")
    return match.group(1)


def _tracked_candidates(repo_root: Path) -> set[str]:
    result = subprocess.run(["git", "ls-files", "--cached", "-z"],
                            cwd=repo_root, check=True, capture_output=True, text=True, encoding="utf-8")
    return set(result.stdout.rstrip('\0').split('\0')) | NEW_RUNTIME_FILES


def _allowed_app_path(relative: str) -> bool:
    posix = PurePosixPath(relative)
    if posix.is_absolute() or '\\' in relative or any(part in EXCLUDED_PARTS or part == '..' for part in posix.parts):
        return False
    if posix.suffix.lower() == ".pdf" or posix.name == ".env" or posix.name == "mineru-api.md":
        return False
    path = posix.as_posix()
    if path in ALLOWED_ROOT_FILES | ALLOWED_SCRIPT_FILES | ALLOWED_RULE_FILES | APP_RESOURCES:
        return True
    return ((posix.parent.as_posix() in {'src', 'webapp'} and posix.suffix == '.py')
            or (posix.parent.as_posix() == 'webapp/static' and posix.suffix in {'.js', '.css', '.html'}))


def _collect_app_files(repo_root: Path) -> list[tuple[Path, str]]:
    collected: list[tuple[Path, str]] = []
    for relative in sorted(_tracked_candidates(repo_root)):
        if not _allowed_app_path(relative):
            continue
        source = repo_root / relative
        if not source.is_file() or source.is_symlink():
            continue
        resolved = source.resolve()
        if repo_root.resolve() not in resolved.parents:
            raise RuntimeError(f"App path escapes repository root: {relative}")
        collected.append((source, f"{DIST_NAME}/app/{PurePosixPath(relative).as_posix()}"))
    required = ALLOWED_ROOT_FILES | ALLOWED_SCRIPT_FILES | ALLOWED_RULE_FILES | NEW_RUNTIME_FILES | {
        'src/file_lock.py', 'src/biff8_writer.py', 'src/pipeline.py', 'src/xls_adapter.py', 'src/xls_validation.py',
        'webapp/app.py', 'webapp/review.py', 'webapp/static/index.html', 'webapp/static/app.js'}
    included = {PurePosixPath(name).relative_to(PurePosixPath(DIST_NAME) / "app").as_posix()
                for _source, name in collected}
    missing = sorted(required - included)
    if missing:
        raise RuntimeError("Missing required app files: " + ", ".join(missing))
    return collected


def _zip_write_file(archive: zipfile.ZipFile, source: Path, name: str, *, executable: bool = False) -> None:
    info = zipfile.ZipInfo(name)
    info.date_time = (2020, 1, 1, 0, 0, 0)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = (0o100755 if executable else 0o100644) << 16
    archive.writestr(info, source.read_bytes())


def _zip_write_bytes(archive: zipfile.ZipFile, data: bytes, name: str) -> None:
    info = zipfile.ZipInfo(name)
    info.date_time = (2020, 1, 1, 0, 0, 0)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o100644 << 16
    archive.writestr(info, data)


def _skill_files(repo_root: Path) -> list[tuple[Path, str]]:
    root = repo_root / "skills" / "financial-report-ocr"
    result = []
    for name in SKILL_FILES:
        source = root / name
        if not source.is_file() or source.is_symlink() or repo_root not in source.resolve().parents:
            raise RuntimeError(f'Missing or invalid skill file: {name}')
        relative = source.relative_to(repo_root).as_posix()
        result.append((source, f"{DIST_NAME}/{relative}"))
    return result


def _audit_extracted(root: Path, expected_template_hash: str, *, python: str | None = None) -> None:
    if {entry.name for entry in root.iterdir()} != ROOT_FILES | {'app', 'skills'}:
        raise RuntimeError('Unexpected package layout')
    files = [path for path in root.rglob("*") if path.is_file()]
    for path in files:
        relative_parts = path.relative_to(root).parts
        relative = path.relative_to(root).as_posix()
        if relative_parts[0] == 'app':
            name = path.relative_to(root / 'app').as_posix()
            if name not in {TEMPLATE_NAME, 'release.json'} and not _allowed_app_path(name):
                raise RuntimeError(f'Unexpected app file: {name}')
        elif relative not in ROOT_FILES and relative not in {f'skills/financial-report-ocr/{name}' for name in SKILL_FILES}:
            raise RuntimeError(f'Unexpected package file: {relative}')
        if any(part in EXCLUDED_PARTS for part in relative_parts):
            raise RuntimeError(f"Forbidden distribution path: {path.relative_to(root)}")
        if path.name in {".env", "mineru-api.md"} or path.suffix.lower() in {".pdf", ".xlsx"}:
            raise RuntimeError(f"Forbidden data file in distribution: {path.relative_to(root)}")
        if path.suffix.lower() == ".xls" and path.name != TEMPLATE_NAME:
            raise RuntimeError(f"Unexpected workbook in distribution: {path.relative_to(root)}")
        if path.suffix in {'.xls', '.traineddata'}:
            continue
        text = path.read_text(encoding='utf-8-sig')
        for pattern in SECRET_PATTERNS:
            if pattern.search(text):
                raise RuntimeError(f"Possible credential found in distribution: {relative}")
    app_root = root / "app"
    template = app_root / TEMPLATE_NAME
    if not template.is_file() or hashlib.sha256(template.read_bytes()).hexdigest() != expected_template_hash:
        raise RuntimeError("Bundled official template SHA-256 does not match TEMPLATE_SHA256")
    readme = root / "README.md"
    if not readme.is_file():
        raise RuntimeError("Top-level distribution README.md is missing")
    if not (root / "install_skill.py").is_file():
        raise RuntimeError("Top-level install_skill.py is missing")
    for launcher_name in ("start_web.cmd", "start_web.sh"):
        launcher = (root / launcher_name).read_text(encoding="utf-8")
        if 'app/start_web.py' not in launcher.replace('\\', '/'):
            raise RuntimeError(f"Top-level {launcher_name} does not launch app/start_web.py")
    launch = root / "skills" / "financial-report-ocr" / "scripts" / "launch.py"
    if not launch.is_file():
        raise RuntimeError("Skill launcher is missing")
    interpreter = python or sys.executable
    environment = os.environ.copy()
    for key in ('FINANCIAL_OCR_APP', 'PYTHONPATH', 'MINERU_API_TOKEN', 'MINERU_TOKEN', 'FINANCIAL_TOKEN_FILE', 'FINANCIAL_DATA_DIR'):
        environment.pop(key, None)
    completed = subprocess.run([interpreter, str(launch), "--no-install", "check"], cwd=root.parent,
                               capture_output=True, text=True, encoding="utf-8", check=False, env=environment, timeout=30)
    try:
        response = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Skill launcher emitted invalid JSON during path audit") from exc
    if (response.get('schema') != 'financial_ocr.agent.v1' or response.get('app_root') != str(app_root.resolve())
            or response.get('code') != 'RUNTIME_UNAVAILABLE'):
        raise RuntimeError("Skill launcher failed to locate app from an unrelated working directory")


def build_distribution_zip(*, output: Path | str | None = None, readme: Path | str | None = None,
                          repo_root: Path | str = REPO_ROOT) -> Path:
    repository = Path(repo_root).resolve()
    version = _version(repository)
    template_hash = _template_sha(repository)
    template_source = repository / TEMPLATE_NAME
    if not template_source.is_file() or hashlib.sha256(template_source.read_bytes()).hexdigest() != template_hash:
        raise RuntimeError("Official report template is missing or its SHA-256 is incorrect")
    readme_source = Path(readme) if readme is not None else repository / "docs" / "kit_README.md"
    if not readme_source.is_absolute():
        readme_source = Path.cwd() / readme_source
    if not readme_source.is_file():
        raise FileNotFoundError(f"Distribution README source not found: {readme_source}")
    if output is None:
        destination = repository / "output" / "releases" / f"{DIST_NAME}-v{version}.zip"
    else:
        destination = Path(output)
        if not destination.is_absolute():
            destination = Path.cwd() / destination
        if destination.exists() and destination.is_dir() or not destination.suffix:
            destination = destination / f"{DIST_NAME}-v{version}.zip"
    destination.parent.mkdir(parents=True, exist_ok=True)
    skill_files = _skill_files(repository)
    app_files = _collect_app_files(repository)
    release = {"version": version, "protocol_major": 1, "template_sha256": template_hash,
               "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as temporary:
        temporary_output = Path(temporary.name)
    try:
        with zipfile.ZipFile(temporary_output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            _zip_write_file(archive, readme_source, f"{DIST_NAME}/README.md")
            _zip_write_file(archive, repository / "start_web.cmd", f"{DIST_NAME}/start_web.cmd")
            _zip_write_file(archive, repository / "start_web.sh", f"{DIST_NAME}/start_web.sh", executable=True)
            _zip_write_file(archive, repository / "install_skill.py", f"{DIST_NAME}/install_skill.py", executable=True)
            for source, member in app_files:
                _zip_write_file(archive, source, member, executable=source.suffix == ".py" and source.name in {"start_web.py", "agent_runner.py"})
            _zip_write_file(archive, template_source, f"{DIST_NAME}/app/{TEMPLATE_NAME}")
            _zip_write_bytes(archive, (json.dumps(release, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
                             f"{DIST_NAME}/app/release.json")
            for source, member in skill_files:
                _zip_write_file(archive, source, member, executable=source.suffix == ".py")
        with tempfile.TemporaryDirectory(prefix="financial-ocr-zip-audit-") as temp_dir:
            extracted = Path(temp_dir)
            with zipfile.ZipFile(temporary_output) as archive:
                if len(set(archive.namelist())) != len(archive.namelist()):
                    raise RuntimeError('Duplicate ZIP member')
                for info in archive.infolist():
                    member = PurePosixPath(info.filename)
                    if member.is_absolute() or ".." in member.parts or member.parts[0] != DIST_NAME or '\\' in info.filename:
                        raise RuntimeError(f"Unsafe ZIP member: {info.filename}")
                archive.extractall(extracted)
            _audit_extracted(extracted / DIST_NAME, template_hash)
        os.replace(temporary_output, destination)
    finally:
        if temporary_output.exists():
            temporary_output.unlink()
    return destination.resolve()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="ZIP 文件路径或输出目录")
    parser.add_argument("--readme", type=Path,
                        help="分发包顶层 README.md 的源文件")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = build_distribution_zip(output=args.output, readme=args.readme)
    except (OSError, RuntimeError, subprocess.CalledProcessError, zipfile.BadZipFile) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
