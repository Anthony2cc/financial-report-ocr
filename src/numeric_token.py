"""Shared conservative parser for OCR numeric amount tokens."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
import re
import unicodedata


@dataclass(frozen=True)
class NumericToken:
    text: str
    normalized: str
    value: Fraction
    sign: int
    integer_digits: tuple[tuple[int, str], ...]
    decimal_digits: tuple[tuple[int, str], ...]


def parse_numeric_token(raw_text: str) -> NumericToken | None:
    """Parse one amount, preserving source positions for repair engines."""
    text = unicodedata.normalize("NFKC", str(raw_text or "")).replace("−", "-").replace("﹣", "-")
    if any(c.isnumeric() and c not in "0123456789０１２３４５６７８９" for c in str(raw_text or "")):
        return None
    compact = re.sub(r"\s+", "", text)
    body = compact.strip("()+-")
    if "," in body and not re.fullmatch(r"[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]*)?", body):
        return None
    normalized = compact.replace(",", "")
    if normalized.startswith("(") and normalized.endswith(")"):
        normalized = "-" + normalized[1:-1]
    if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)", normalized):
        return None
    try:
        value = Fraction(Decimal(normalized))
    except Exception:
        return None
    decimal_index = text.find(".")
    integer_digits = tuple((i, c) for i, c in enumerate(text)
                           if c in "0123456789" and (decimal_index < 0 or i < decimal_index))
    decimal_digits = tuple((i, c) for i, c in enumerate(text)
                           if c in "0123456789" and decimal_index >= 0 and i > decimal_index)
    return NumericToken(text, normalized, value, -1 if normalized.startswith("-") else 1,
                        integer_digits, decimal_digits)
