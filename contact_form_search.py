"""Detect form-related traces in page text while ignoring Markdown code."""

from enum import Enum
import re

from email_string_search import email_string_search


class ContactFormSignal(str, Enum):
    raw_form_in_inline_code = "raw_html"
    vendor_link = "vendor_link"
    label_run = "label_run"
    required_marker = "required_marker"
    button_line = "button_line"
    consent_or_captcha = "consent_or_captcha"
    heading_intent = "heading_intent"
    whitespace_hole = "whitespace_hole"
    cta_phrase = "cta_phrase"


_FENCED_CODE_RE = re.compile(
    r"(?ms)^ {0,3}(\x60{3,}|~{3,})[^\n]*\n"
    r".*?(?:^ {0,3}\1[\x60~]*[ \t]*$|\Z)"
)
_INLINE_CODE_RE = re.compile(r"\x60[^\x60\n]{0,200}\x60")
_INVISIBLE_TEXT_CHARS = str.maketrans("", "", "\u00ad\u200b\u200c\u200d\u2060\ufeff")
_RAW_FORM_TAG_RE = re.compile(r"(?i)<(?:form|input|textarea|select)\b")
_VENDOR_LINK_RE = re.compile(
    r"""(?i)(?:\]\(<?|(?:src|href)\s*=\s*["'])"""
    r"""(?:https?:)?//(?:[\w-]+\.)*"""
    r"""(?:(?:forms\.gle|forms\.google\.com|jotform\.com)(?=[/?#"')>\s]|$)"""
    r"""|docs\.google\.com/forms(?:[/?#]|$)"""
    r"""|typeform\.com/to/|tally\.so/r/)"""
)

_LABEL = (
    r"(?:first name|last name|email(?: address)?|phone(?: number)?|"
    r"name|subject|message|address|city|state|zip(?: code)?|"
    r"organization|school|club)"
)
_LABEL_RUN_RE = re.compile(
    r"(?mi)(?:^[ \t]*[*_]{0,3}(?:"
    + _LABEL
    + r")[*_]{0,3}(?: ?\((?:required|optional)\))?"
    r"(?: ?(?:\\?\*|:))*[ \t]*(?:\n|\Z)(?:[ \t]*\n)*){3}"
)
_REQUIRED_MARKER_RE = re.compile(
    r"(?mi)^[ \t]*(?:" + _LABEL + r")[ \t]*\\?\*[ \t]*$"
)
_BUTTON_LINE_RE = re.compile(
    r"(?mi)^[ \t]*(?:submit|send(?: message)?|subscribe|sign up|"
    r"request info(?:rmation)?)[ \t]*$"
)
_CONSENT_OR_CAPTCHA_RE = re.compile(
    r"(?i)\bby (?:submitting|clicking)\b.{0,80}?\b(?:agree|consent)\b"
    r"|\bmessage (?:and data )?rates may apply\b"
    r"|\bprotected by (?:recaptcha|hcaptcha)\b"
    r"|\bi['’]m not a robot\b"
)
_INTENT = r"(?:contact(?! lenses?)|request (?:information|info))"
_ATX_HEADING_RE = re.compile(
    r"(?mi)^ {0,3}#{1,6}[ \t]+[^\n]*\b" + _INTENT + r"\b"
)
_SETEXT_HEADING_RE = re.compile(
    r"(?mi)^ {0,3}(?![\s#])[^\n]*\b"
    + _INTENT
    + r"\b[^\n]*\n {0,3}(?:={2,}|-{2,})[ \t]*$"
)
_WHITESPACE_HOLE_RE = re.compile(
    r"(?m)^ {0,3}#{1,6}[ \t]+[^\n]*\n"
    r"(?:(?:[ \t\u00a0]*\n){2,}|[ \t\u00a0]+\n)(?=\S)"
)
_CTA_RE = re.compile(
    r"(?i)\b(?:submit|fill out|complete) "
    r"(?:the |this |your |our )?(?:form|information|details|request)\b"
    r"|\bform (?:below|above)\b"
    r"|\bwe['’]ll (?:be in touch|get back|contact you|connect you)\b"
)
_CONTACT_URI_RE = re.compile(
    r"""(?i)(?:\]\(\s*<?|href\s*=\s*["'])\s*(?:mailto|tel):"""
)

SIGNAL_WEIGHTS = {
    "raw_html": 4,
    "label_run": 4,
    "vendor_link": 3,
    "consent_or_captcha": 3,
    "heading_intent": 2,
    "cta_phrase": 2,
    "required_marker": 2,
    "button_line": 1,
    "whitespace_hole": 1,
    "no_contact_method": 1,
}
CONTACT_FORM_LIKELY_THRESHOLD = 4


def _without_code(markdown: str) -> str:
    without_fences = _FENCED_CODE_RE.sub("", markdown)
    without_inline_code = _INLINE_CODE_RE.sub("", without_fences)
    return without_inline_code.replace("\u00a0", " ").translate(_INVISIBLE_TEXT_CHARS)


def contact_form_search(markdown: str) -> list[ContactFormSignal]:
    """Return each form-related signal found outside Markdown code."""
    searchable_text = _without_code(markdown)
    patterns = (
        (ContactFormSignal.raw_form_in_inline_code, _RAW_FORM_TAG_RE),
        (ContactFormSignal.vendor_link, _VENDOR_LINK_RE),
        (ContactFormSignal.label_run, _LABEL_RUN_RE),
        (ContactFormSignal.required_marker, _REQUIRED_MARKER_RE),
        (ContactFormSignal.button_line, _BUTTON_LINE_RE),
        (ContactFormSignal.consent_or_captcha, _CONSENT_OR_CAPTCHA_RE),
        (ContactFormSignal.heading_intent, _ATX_HEADING_RE),
        (ContactFormSignal.heading_intent, _SETEXT_HEADING_RE),
        (ContactFormSignal.whitespace_hole, _WHITESPACE_HOLE_RE),
        (ContactFormSignal.cta_phrase, _CTA_RE),
    )
    found = []
    for signal, pattern in patterns:
        if pattern.search(searchable_text) and signal not in found:
            found.append(signal)
    return found


def contact_form_likely(markdown: str) -> bool:
    """Return whether unique form-related signals reach the score threshold."""
    searchable_text = _without_code(markdown)
    signals = {
        signal.value for signal in contact_form_search(searchable_text)
    }
    if "heading_intent" in signals and not (
        email_string_search(searchable_text)
        or _CONTACT_URI_RE.search(searchable_text)
    ):
        signals.add("no_contact_method")
    score = sum(SIGNAL_WEIGHTS[signal] for signal in signals)
    return score >= CONTACT_FORM_LIKELY_THRESHOLD
