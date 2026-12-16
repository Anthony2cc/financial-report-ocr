"""Cross-platform virtual-environment bootstrap shared by launchers."""
from __future__ import annotations

from pathlib import Path
import os
import subprocess
import sys
import venv

from src.file_lock import FileLock


CORE_IMPORT_CHECK = "import sys; sys.prefix != sys.base_prefix or sys.exit(90); import fitz,pydantic,requests,bs4,xlrd,olefile"
IMPORT_CHECK = CORE_IMPORT_CHECK + "; import fastapi,uvicorn,multipart,dotenv"


def venv_python(app_root: Path | str, platform_name: str | None = None) -> Path:
    """Return the native interpreter path without resolving symlinks."""
    root = Path(app_root)
    windows = (platform_name or os.name).lower() in ('nt', 'win32', 'windows')
    return root / ".venv" / ("Scripts/python.exe" if windows else "bin/python")


def _check_imports(python: Path, extras: str = "web") -> bool:
    imports = IMPORT_CHECK if "web" in extras.split(",") else CORE_IMPORT_CHECK
    try:
        result = subprocess.run(
            [str(python), "-c", imports],
            cwd=python.parents[2],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except OSError as exc:
        raise RuntimeError('Local .venv interpreter cannot start. Recreate it before continuing.') from exc
    if result.returncode == 90:
        raise RuntimeError('Local .venv is incomplete. Recreate it before installing dependencies.')
    return result.returncode == 0


def _install(python: Path, app_root: Path, extras: str, *, web_launcher=False) -> None:
    requirement = "."
    if extras:
        requirement += "[" + extras + "]"
    output = {} if web_launcher else {'stdout': sys.stderr}
    subprocess.run([str(python), "-m", "pip", "install", requirement], cwd=app_root, check=True, **output)


def ensure_interpreter(root: Path, python: Path, *, install: bool, extras: str, web_launcher=False) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    os.environ["PYTHONUTF8"] = "1"
    os.environ["PYTHONIOENCODING"] = "utf-8"
    lock = FileLock(root / ".venv.lock", timeout=300, poll_interval=0.2)
    with lock:
        if not python.is_file():
            if not install:
                raise RuntimeError("Local .venv is missing. Run without --no-install to create it.")
            venv.EnvBuilder(with_pip=True).create(root / ".venv")
        if not python.is_file():
            raise RuntimeError("Local .venv is incomplete. Recreate it before starting the service.")
        if not _check_imports(python, extras):
            if not install:
                raise RuntimeError("Web dependencies are missing. Install with python -m pip install \".[web]\".")
            try:
                _install(python, root, extras, web_launcher=web_launcher)
            except (OSError, subprocess.CalledProcessError) as exc:
                raise RuntimeError("Unable to install the application's Python dependencies.") from exc
            if not _check_imports(python, extras):
                raise RuntimeError("Web dependencies remain unavailable after installation.")
    return python


def ensure_venv(app_root: Path | str, *, install: bool = True, extras: str = 'web') -> Path:
    """Create and validate ``app_root/.venv`` under a cross-process lock."""
    root = Path(app_root).expanduser().absolute()
    return ensure_interpreter(root, venv_python(root), install=install, extras=extras)


__all__ = ["IMPORT_CHECK", "ensure_interpreter", "ensure_venv", "venv_python"]
