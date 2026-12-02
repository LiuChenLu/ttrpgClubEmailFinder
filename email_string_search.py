"""In-memory email candidate extraction from page text."""

from __future__ import annotations

import html
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from urllib.parse import unquote


@dataclass(frozen=True)
class EmailCandidate:
    address: str
    start: int
    end: int


_INVISIBLE_CHARS = str.maketrans("", "", "\u00ad\u200b\u200c\u200d\u2060\ufeff")
_MARKDOWN_ESCAPE_RE = re.compile(r"\\([^\w\s]|_)")
_OBFUSCATED_AT_RE = re.compile(
    r"(?:\[\s*(?:at|@)\s*\]|\(\s*at\s*\)|\{\s*at\s*\}|"
    r"(?<![A-Za-z0-9])(?:at|arobase|arroba|chez)(?![A-Za-z0-9]))",
    re.IGNORECASE,
)
_OBFUSCATED_DOT_RE = re.compile(
    r"(?:\[\s*(?:dot|\.)\s*\]|\(\s*dot\s*\)|\{\s*dot\s*\}|"
    r"(?<![A-Za-z0-9])(?:dot|punto|punkt|point|ponto)(?![A-Za-z0-9]))",
    re.IGNORECASE,
)
_SPELLED_LETTERS_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:[A-Za-z0-9][ \t-]+){1,}[A-Za-z0-9](?![A-Za-z0-9])"
)
_HASH_REPLACEMENT_HINT_RE = re.compile(
    r"\breplace\s+#\s+with\s+@", re.IGNORECASE
)
_HASH_EMAIL_RE = re.compile(
    r"(?P<local>[A-Za-z0-9._%+-]+)\s*#\s*"
    r"(?P<domain>(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,})"
)
_DECOY_DOMAIN_TOKEN_RE = re.compile(
    r"(?i)(?<=@)nospam(?=\.)|\.nospam(?=\.)"
)
_SPLIT_EMAIL_RE = re.compile(
    r"(?i)\buser\s*:\s*(?P<local>[A-Za-z0-9._%+-]+)"
    r"\s*[,;]\s*domain\s*:\s*"
    r"(?P<domain>(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,})"
)
_CLOUDFLARE_EMAIL_RE = re.compile(
    r"/cdn-cgi/l/email-protection#(?P<payload>[0-9A-Fa-f]+)"
)

_BASELINE_EMAIL_RE = re.compile(
    r"(?<![\w.%+-])(?P<email>[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})"
)
_STRICT_EMAIL_RE = re.compile(
    r"(?<![\w.%+-])(?P<email>[A-Za-z0-9._%+-]+@"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+"
    r"[A-Za-z]{2,63})"
)
_UNICODE_EMAIL_RE = re.compile(
    r"(?<![\w.%+-])(?P<email>[\w.+%-]+@(?:[\w-]+\.)+[^\W\d_]{2,})"
)
_MARKDOWN_MAILTO_RE = re.compile(
    r"(?i)\[[^\]]*\]\(<?mailto:(?P<email>[^)>\s?#]+)"
)
_REFERENCE_MAILTO_RE = re.compile(
    r"(?im)^\s*\[[^\]]+\]:\s*<?mailto:(?P<email>[^>\s?#]+)"
)
_AUTOLINK_EMAIL_RE = re.compile(r"<(?P<email>[^<>\s@]+@[^<>\s@]+)>")
_HTML_MAILTO_RE = re.compile(
    r"""(?i)href\s*=\s*["']mailto:(?P<email>[^"'\s?#]+)"""
)
_URL_SCHEME_RE = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://")
_URL_AUTHORITY_END_RE = re.compile(r"[/\\?#\s]")
_FILE_SUFFIXES = frozenset(
    {"bmp", "gif", "ico", "jpeg", "jpg", "png", "svg", "webp"}
)
_PLACEHOLDER_DOMAINS = frozenset(
    {"example.com", "example.net", "example.org"}
)


def decode_cloudflare_email(payload: str) -> str | None:
    """Decode a Cloudflare email-protection hexadecimal payload."""
    try:
        encoded = bytes.fromhex(payload)
    except (ValueError, UnicodeDecodeError):
        return None

    if len(encoded) < 2:
        return None

    key = encoded[0]
    try:
        return bytes(byte ^ key for byte in encoded[1:]).decode("ascii")
    except UnicodeDecodeError:
        return None


def _compact_spelled_letters(text: str) -> str:
    def compact_if_email_adjacent(match: re.Match[str]) -> str:
        before = text[: match.start()].rstrip()
        after = text[match.end() :].lstrip()
        if before.endswith(("@", ".")) or after.startswith(("@", ".")):
            return re.sub(r"[ \t-]+", "", match.group(0))
        return match.group(0)

    return _SPELLED_LETTERS_RE.sub(compact_if_email_adjacent, text)


def normalize_search_result(text: str) -> str:
    """Normalize a scratch copy of page text before searching it."""
    text = _MARKDOWN_ESCAPE_RE.sub(r"\1", text)
    text = html.unescape(text)
    text = unquote(text)
    text = html.unescape(text)
    text = unicodedata.normalize("NFKC", text).translate(_INVISIBLE_CHARS)
    text = _CLOUDFLARE_EMAIL_RE.sub(
        lambda match: decode_cloudflare_email(match.group("payload"))
        or match.group(0),
        text,
    )
    if _HASH_REPLACEMENT_HINT_RE.search(text):
        text = _HASH_EMAIL_RE.sub(r"\g<local>@\g<domain>", text)
    text = _SPLIT_EMAIL_RE.sub(r"\g<local>@\g<domain>", text)
    text = _OBFUSCATED_AT_RE.sub("@", text)
    text = _OBFUSCATED_DOT_RE.sub(".", text)
    text = _DECOY_DOMAIN_TOKEN_RE.sub("", text)
    text = re.sub(r"[_\s]*@[_\s]*", "@", text)
    text = re.sub(r"@\.+", "@", text)
    text = re.sub(r"[_\s]*\.[_\s]*", ".", text)
    return _compact_spelled_letters(text)


def _candidate_from_match(
    match: re.Match[str], text_length: int, *, reversed_text: bool = False
) -> EmailCandidate:
    start, end = match.span("email")
    if reversed_text:
        start, end = text_length - end, text_length - start
    return EmailCandidate(match.group("email"), start, end)


def email_regex_search(text: str) -> list[EmailCandidate]:
    """Find email-shaped text and supported Markdown/HTML mailto syntax."""
    candidates: list[EmailCandidate] = []
    email_patterns = (
        _BASELINE_EMAIL_RE,
        _STRICT_EMAIL_RE,
        _UNICODE_EMAIL_RE,
        _MARKDOWN_MAILTO_RE,
        _REFERENCE_MAILTO_RE,
        _AUTOLINK_EMAIL_RE,
        _HTML_MAILTO_RE,
    )
    for pattern in email_patterns:
        candidates.extend(
            _candidate_from_match(match, len(text))
            for match in pattern.finditer(text)
        )

    reversed_text = text[::-1]
    for pattern in (
        _BASELINE_EMAIL_RE,
        _STRICT_EMAIL_RE,
        _UNICODE_EMAIL_RE,
    ):
        candidates.extend(
            _candidate_from_match(match, len(text), reversed_text=True)
            for match in pattern.finditer(reversed_text)
        )
    return candidates


def _is_local_char(char: str) -> bool:
    return char.isalnum() or char in "._%+-"


def _is_domain_char(char: str) -> bool:
    return char.isalnum() or char in ".-"


def _scan_at_signs(text: str) -> list[EmailCandidate]:
    candidates: list[EmailCandidate] = []
    at = text.find("@")
    while at != -1:
        start = at
        while start > 0 and _is_local_char(text[start - 1]):
            start -= 1
        end = at + 1
        while end < len(text) and _is_domain_char(text[end]):
            end += 1

        domain_end = end
        while domain_end > at + 1 and text[domain_end - 1] in ".-":
            domain_end -= 1
        if start < at and domain_end > at + 1:
            candidates.append(
                EmailCandidate(
                    f"{text[start:at]}@{text[at + 1:domain_end]}",
                    start,
                    domain_end,
                )
            )
        at = text.find("@", at + 1)
    return candidates


def _scan_mailto_targets(text: str) -> list[EmailCandidate]:
    candidates: list[EmailCandidate] = []
    lower_text = text.lower()
    offset = 0
    delimiters = set(")>'\"?#[,;\r\n\t ")
    while (mailto_start := lower_text.find("mailto:", offset)) != -1:
        start = mailto_start + len("mailto:")
        end = start
        while end < len(text) and text[end] not in delimiters:
            end += 1
        if end > start:
            candidates.append(EmailCandidate(text[start:end], start, end))
        offset = start
    return candidates


def email_non_regex_search(text: str) -> list[EmailCandidate]:
    """Find candidates with delimiter scans, including explicit mailto targets."""
    return [*_scan_at_signs(text), *_scan_mailto_targets(text)]


def _is_valid_email(address: str) -> bool:
    if address.count("@") != 1:
        return False
    local, domain = address.split("@")
    local_length = len(local.encode("utf-8"))
    if (
        not local
        or local_length > 64
        or local.startswith(".")
        or local.endswith(".")
        or ".." in local
        or any(not _is_local_char(char) for char in local)
    ):
        return False

    labels = domain.split(".")
    if len(labels) < 2:
        return False
    encoded_labels: list[bytes] = []
    for label in labels:
        if (
            not label
            or label.startswith("-")
            or label.endswith("-")
            or any(not (char.isalnum() or char == "-") for char in label)
        ):
            return False
        try:
            encoded_label = label.encode("idna")
        except UnicodeError:
            return False
        if len(encoded_label) > 63:
            return False
        encoded_labels.append(encoded_label)

    tld = labels[-1]
    encoded_domain_length = sum(map(len, encoded_labels)) + len(labels) - 1
    return (
        2 <= len(tld) <= 63
        and tld.isalpha()
        and local_length + 1 + encoded_domain_length <= 254
    )


def _is_url_userinfo(text: str, candidate: EmailCandidate) -> bool:
    for scheme in _URL_SCHEME_RE.finditer(text, 0, candidate.start):
        authority_start = scheme.end()
        authority_end_match = _URL_AUTHORITY_END_RE.search(
            text, authority_start
        )
        authority_end = (
            authority_end_match.start()
            if authority_end_match is not None
            else len(text)
        )
        if authority_start <= candidate.start and candidate.end <= authority_end:
            return True
    return False


def _is_ssh_remote(text: str, candidate: EmailCandidate) -> bool:
    local = candidate.address.partition("@")[0]
    if local.casefold() != "git" or not text[candidate.end :].startswith(":"):
        return False
    return candidate.end + 1 < len(text) and not text[candidate.end + 1].isspace()


def post_filter_and_dedup(
    candidates: Sequence[EmailCandidate], normalized_text: str
) -> list[str]:
    """Validate candidates, reject common page-text false positives, and dedupe."""
    results: list[str] = []
    seen: set[str] = set()
    for candidate in sorted(candidates, key=lambda item: (item.start, item.end)):
        address = candidate.address
        if not _is_valid_email(address):
            continue
        domain = address.rsplit("@", 1)[1]
        if (
            domain.casefold() in _PLACEHOLDER_DOMAINS
            or domain.rsplit(".", 1)[-1].casefold() in _FILE_SUFFIXES
            or _is_url_userinfo(normalized_text, candidate)
            or _is_ssh_remote(normalized_text, candidate)
        ):
            continue
        key = address.casefold()
        if key in seen:
            continue
        seen.add(key)
        results.append(address)
    return results


def email_string_search(text: str) -> list[str]:
    """Return unique email candidates from normalized page text in source order."""
    normalized_text = normalize_search_result(text)
    candidates = [
        *email_regex_search(normalized_text),
        *email_non_regex_search(normalized_text),
    ]
    return post_filter_and_dedup(candidates, normalized_text)
