"""Portable artifact references, relative to the JSON file that owns them.

Historical absolute references inside a moved job are rebased to that job. This
is path resolution, not authorization: HTTP callers still enforce containment.
"""
from pathlib import Path
import os

PATH_KEYS = {'source_pdf', 'source_pdf_path', 'financial_report_path', 'report_path', 'report',
             'markdown_file', 'markdown_path', 'initial_markdown_path', 'content_list_path',
             'layout_path', 'ledger_path', 'ledger', 'phase1', 'phase2', 'phase3',
             'attempt', 'path', 'phase1_path', 'phase2_directory', 'previous_ledger'}


def resolve_artifact(reference, base):
    base = Path(base).resolve()
    path = Path(reference)
    if not path.is_absolute():
        local = (base / path).resolve()
        if local.exists():
            return local
        # Legacy project-relative references.
        project = Path(__file__).resolve().parents[1] / path
        return project.resolve() if project.exists() else local
    parts = path.parts
    for ancestor in (base, *base.parents):
        if ancestor.parent.name == 'jobs' and ancestor.name in parts:
            index = parts.index(ancestor.name)
            return ancestor.joinpath(*parts[index + 1:]).resolve()
    if path.exists():
        return path.resolve()
    # CLI deliveries may also have been moved as a directory, without jobs/.
    for ancestor in (base, *base.parents):
        if ancestor.name in parts and ancestor.name not in ('', '/', 'Users', 'tmp'):
            index = len(parts) - 1 - list(reversed(parts)).index(ancestor.name)
            candidate = ancestor.joinpath(*parts[index + 1:])
            if candidate.exists():
                return candidate.resolve()
    return path


def path_payload(value, base, *, relative=True):
    """Translate named artifact paths without touching cell IDs or text evidence."""
    if isinstance(value, list):
        return [path_payload(item, base, relative=relative) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        if key in PATH_KEYS and isinstance(item, str) and item:
            path = resolve_artifact(item, base)
            result[key] = os.path.relpath(path, Path(base).resolve()) if relative else str(path)
        else:
            result[key] = path_payload(item, base, relative=relative)
    return result
