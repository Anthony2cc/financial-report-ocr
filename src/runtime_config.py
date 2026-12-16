"""Shared runtime configuration helpers.

The web application and the agent launcher use the same credential lookup
order.  This module deliberately keeps token values out of diagnostics and
returns only a source label alongside a resolved value.
"""
from __future__ import annotations

from pathlib import Path
import os
import re
from typing import Optional


_TOKEN_ASSIGNMENT = re.compile(r'''\btoken\s*=\s*['"]([^'"\r\n]+)['"]''', re.IGNORECASE)
_DOTENV_ASSIGNMENT = re.compile(
    r'''^\s*(?:export\s+)?(?P<key>MINERU_API_TOKEN|MINERU_TOKEN|FINANCIAL_DATA_DIR|FINANCIAL_TOKEN_FILE)'''
    r'''\s*=\s*(?P<value>"[^"\r\n]*"|'[^'\r\n]*'|[^'"\s#][^\r\n]*?)?(?:\s+#.*)?\s*$''',
    re.IGNORECASE,
)


def _clean_value(value: object) -> Optional[str]:
    if value is None:
        return None
    text = str(value).lstrip("\ufeff").strip()
    if not text:
        return None
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        text = text[1:-1].strip()
    return text or None


def _read_token_file(path: Path, *, required=False) -> Optional[str]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        if required:
            raise
        return None
    match = _TOKEN_ASSIGNMENT.search(text)
    return _clean_value(match.group(1)) if match else None


def _read_dotenv(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return {}
    values = {}
    for line in text.splitlines():
        match = _DOTENV_ASSIGNMENT.match(line)
        if not match:
            continue
        values[match.group('key').upper()] = _clean_value(match.group('value'))
    return values


def resolve_credential_paths(
    app_root: Path | str,
    data_dir: Path | str | None = None,
    token_file: Path | str | None = None,
    *,
    dotenv: Optional[dict] = None,
) -> tuple[Path, Path]:
    """Use app-relative paths and the same process/file precedence on both clients."""
    root = Path(app_root).expanduser().absolute()
    if dotenv is None:
        dotenv = _read_dotenv(root / '.env')

    def configured_path(explicit, name, default):
        value = explicit or _clean_value(os.getenv(name)) or dotenv.get(name) or default
        return root / Path(value).expanduser()

    return (configured_path(data_dir, 'FINANCIAL_DATA_DIR', 'output/webui'),
            configured_path(token_file, 'FINANCIAL_TOKEN_FILE', 'mineru-api.md'))


def resolve_mineru_credential(
    app_root: Path | str,
    data_dir: Path | str | None = None,
    token_file: Path | str | None = None,
) -> tuple[Optional[str], str]:
    """Resolve the shared MinerU credential and its non-sensitive source.

    The order is environment, project ``.env``, WebUI's saved key, and the
    legacy token file.  Missing or malformed files are treated as absent so a
    stale optional file cannot prevent a later valid source from being used.
    """
    root = Path(app_root).expanduser()
    if not root.is_absolute():
        root = root.resolve()

    for name in ("MINERU_API_TOKEN", "MINERU_TOKEN"):
        value = _clean_value(os.environ.get(name))
        if value:
            return value, "env"

    dotenv = _read_dotenv(root / '.env')
    dotenv_value = dotenv.get('MINERU_API_TOKEN') or dotenv.get('MINERU_TOKEN')
    if dotenv_value:
        return dotenv_value, "dotenv"

    data_path, legacy = resolve_credential_paths(root, data_dir, token_file, dotenv=dotenv)
    webui_value = _read_token_file(data_path / "mineru-api.md")
    if webui_value:
        return webui_value, "webui_saved"

    value = _read_token_file(legacy)
    if value:
        return value, 'token_file'
    return None, "none"


__all__ = ["resolve_credential_paths", "resolve_mineru_credential"]
