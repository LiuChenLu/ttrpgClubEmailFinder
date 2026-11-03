"""Text normalization for everything the pipeline stores in the database.

Every stage that inserts a title, snippet, page text, institution name, alias or
city calls `normalize_text`; every URL goes through `normalize_url`. The
database holds normalized text, and Tavily's untouched reply is kept next to it
(`search.raw_response`), so a change here can be re-applied without paying for
new searches.

Changing a rule changes the stored text, and so the Stage 2b request hash of any
title or name it touches. `report_cache_drift.py` counts the saved model replies
that would stop matching.

Has no dependency on the tavily package or on .env.
"""

from __future__ import annotations

import re
import unicodedata

# NULs turn up in scraped text. \t and \n carry meaning, so they stay.
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# A URL has no valid use for any control character, \t and \n included.
_URL_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

_QUOTES = str.maketrans(
    {
        "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",
        "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"',
    }
)


def normalize_text(text: str | None) -> str | None:
    """Line endings to \\n, NFKC (fullwidth `＆` to `&`, no-break space to a
    space), curly quotes to straight ones, and control characters removed.
    `None` stays `None`.
    """
    if text is None:
        return None
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = unicodedata.normalize("NFKC", text).translate(_QUOTES)
    return _CONTROL_CHAR_RE.sub("", text)


def normalize_url(url: str | None) -> str | None:
    """Strip surrounding whitespace and delete control characters, nothing else.

    Rewriting any other character inside a URL can point it at a different page,
    so unlike `normalize_text` this never touches quotes or Unicode forms.
    """
    if url is None:
        return None
    return _URL_CONTROL_CHAR_RE.sub("", url).strip()
