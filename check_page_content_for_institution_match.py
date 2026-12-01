"""Check page text for an institution name or alias."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from normalize_text import normalize_text

MatchStatus = Literal["matched", "not_matched", "not_evaluable"]

_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class InstitutionPageMatch:
    status: MatchStatus
    matched_term: str | None


def _normalize_for_match(value: str) -> str:
    normalized = normalize_text(value)
    if normalized is None:
        raise TypeError("match text must not be None")
    return _WHITESPACE_RE.sub(" ", normalized).strip().casefold()


def _contains_term(text: str, term: str) -> bool:
    prefix = r"(?<!\w)" if term[0].isalnum() or term[0] == "_" else ""
    suffix = r"(?!\w)" if term[-1].isalnum() or term[-1] == "_" else ""
    return re.search(f"{prefix}{re.escape(term)}{suffix}", text) is not None


def check_page_content_for_institution_match(
    page_text: str,
    *,
    institution_name: str | None,
    aliases: Sequence[str] | None,
) -> InstitutionPageMatch:
    """Find the first full-name or alias occurrence in page text."""
    terms: list[tuple[str, str]] = []
    seen: set[str] = set()
    for term in (institution_name, *(aliases or ())):
        if term is None:
            continue
        if not isinstance(term, str):
            raise TypeError("institution names and aliases must be strings")
        normalized_term = _normalize_for_match(term)
        if normalized_term and normalized_term not in seen:
            seen.add(normalized_term)
            terms.append((term, normalized_term))

    if not terms:
        return InstitutionPageMatch("not_evaluable", None)

    normalized_page = _normalize_for_match(page_text)
    for original_term, normalized_term in terms:
        if _contains_term(normalized_page, normalized_term):
            return InstitutionPageMatch("matched", original_term)
    return InstitutionPageMatch("not_matched", None)
