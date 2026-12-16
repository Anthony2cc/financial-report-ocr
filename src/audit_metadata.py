"""Shared OCR normalization for auditor document numbers."""
from __future__ import annotations

import re
import unicodedata


_YEAR_BRACKET = r"(?:[([【〔（](?:19|20)\d{2}[)\]】〕）]|(?:19|20)\d{2})"
_AUDIT_TYPE = r"(?:财审字|会审字|审报字|师报字|审字|报字|专字|核字|验字|审会|审)"
_AUDIT_NUMBER = re.compile(
    r"[A-Z]{2,12}/(?:19|20)\d{2}[A-Z0-9-]{3,30}|"
    r"(?:" + _YEAR_BRACKET + r")?[一-鿿A-Za-z]{1,30}(?:" + _YEAR_BRACKET + r")?"
    + _AUDIT_TYPE + r"(?:" + _YEAR_BRACKET + r")?第?[A-Za-z0-9\-—]{1,30}号"
)


def normalize_audit_number_text(value: str) -> str:
    """Normalize OCR whitespace and compatibility punctuation, not content."""
    text = unicodedata.normalize("NFKC", str(value or ""))
    return re.sub(r"[ \t　]+", "", text)


def audit_number_candidates(value: str) -> list[str]:
    """Return distinct auditor-number candidates in their normalized form."""
    text = normalize_audit_number_text(value)
    return list(dict.fromkeys(match.group(0) for match in _AUDIT_NUMBER.finditer(text)))


def extract_audit_number(value: str) -> str | None:
    """Return a number only when exactly one candidate is present."""
    candidates = audit_number_candidates(value)
    return candidates[0] if len(candidates) == 1 else None
