import pytest

from normalize_text import normalize_text, normalize_url


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("plain", "plain"),
        ("", ""),
        ("a\r\nb\rc", "a\nb\nc"),
        ("D\uff06D club", "D&D club"),  # fullwidth ampersand
        ("non\u00a0breaking", "non breaking"),
        ("\u2018single\u2019 \u201cdouble\u201d", "'single' \"double\""),
        ("low\u201a \u201ehigh", "low' \"high"),
        ("nul\x00 and\x07bell\x1b\x7f", "nul andbell"),
        ("keep\ttab\nand newline", "keep\ttab\nand newline"),
        ("caf\u00e9", "caf\u00e9"),  # accents are not stripped
        ("\ufb01nd", "find"),  # NFKC ligature
    ],
)
def test_normalize_text(raw, expected):
    assert normalize_text(raw) == expected


def test_none_stays_none():
    assert normalize_text(None) is None
    assert normalize_url(None) is None


def test_normalizing_twice_changes_nothing():
    once = normalize_text("\u201cD\uff06D\u201d\r\n\x00")

    assert normalize_text(once) == once


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://example.edu/clubs", "https://example.edu/clubs"),
        ("  https://example.edu/a \n", "https://example.edu/a"),
        ("https://example.edu/a\tb\x00c", "https://example.edu/abc"),
        # Nothing inside a URL is rewritten.
        ("https://example.edu/it\u2019s", "https://example.edu/it\u2019s"),
        ("https://example.edu/\uff06", "https://example.edu/\uff06"),
        ("https://example.edu/a%20b?q=\u201c", "https://example.edu/a%20b?q=\u201c"),
    ],
)
def test_normalize_url(raw, expected):
    assert normalize_url(raw) == expected
