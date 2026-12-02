import pytest

import email_string_search


def test_email_string_search_returns_all_emails_in_order():
    content = (
        "Contact gaming@example.edu or "
        "club.officers+contact@sub.example.org."
    )

    assert email_string_search.email_string_search(content) == [
        "gaming@example.edu",
        "club.officers+contact@sub.example.org",
    ]


@pytest.mark.parametrize("content", ["", "No address is listed here."])
def test_email_string_search_returns_empty_list_without_emails(content):
    assert email_string_search.email_string_search(content) == []


def test_email_string_search_excludes_trailing_punctuation():
    assert email_string_search.email_string_search(
        "Contact: (gaming@example.edu),"
    ) == ["gaming@example.edu"]


def test_email_string_search_skips_invalid_and_truncated_candidates():
    content = "müller@x.com, invalid@localhost, valid@clubs.edu"

    assert email_string_search.email_string_search(content) == [
        "müller@x.com",
        "valid@clubs.edu",
    ]


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("name&#64;clubs.edu", ["name@clubs.edu"]),
        ("name%40clubs.edu", ["name@clubs.edu"]),
        (r"jane\_doe@clubs.edu", ["jane_doe@clubs.edu"]),
        ("name [at] clubs [dot] edu", ["name@clubs.edu"]),
        ("ｊａｎｅ＠clubs.edu", ["jane@clubs.edu"]),
        ("ude.sbulc@eman", ["name@clubs.edu"]),
    ],
)
def test_email_string_search_normalizes_supported_obfuscations(content, expected):
    assert email_string_search.email_string_search(content) == expected


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("jane{at}clubs{dot}edu", ["jane@clubs.edu"]),
        ("jane[@]clubs[.]edu", ["jane@clubs.edu"]),
        ("jane at clubs dot edu", ["jane@clubs.edu"]),
        ("jane_at_clubs_dot_edu", ["jane@clubs.edu"]),
        ("jane arobase clubs punto edu", ["jane@clubs.edu"]),
        ("jane arroba clubs punkt edu", ["jane@clubs.edu"]),
        ("jane chez clubs point edu", ["jane@clubs.edu"]),
        ("jane chez clubs ponto edu", ["jane@clubs.edu"]),
        ("j a n e @ c l u b s . e d u", ["jane@clubs.edu"]),
        ("jane at clubs dot e-d-u", ["jane@clubs.edu"]),
        ("jane@NOSPAM.clubs.edu", ["jane@clubs.edu"]),
        ("jane#clubs.edu (replace # with @)", ["jane@clubs.edu"]),
        ("user: jane, domain: clubs.edu", ["jane@clubs.edu"]),
    ],
)
def test_email_string_search_normalizes_additional_obfuscations(
    content, expected
):
    assert email_string_search.email_string_search(content) == expected


def test_email_string_search_decodes_cloudflare_obfuscated_email():
    content = (
        "[[email protected]]("
        "/cdn-cgi/l/email-protection"
        "#e99d9f889c8e819da985889c9b8c859b808d8e8cc78c8d9c)**"
    )

    assert email_string_search.email_string_search(content) == [
        "tvaught@laurelridge.edu"
    ]


@pytest.mark.parametrize(
    "content",
    [
        "[Contact us](mailto:club@clubs.edu)",
        "[Contact]: mailto:club@clubs.edu",
        "<club@clubs.edu>",
        '<a href="mailto:club@clubs.edu">Contact us</a>',
    ],
)
def test_email_string_search_finds_markdown_and_html_mailto(content):
    assert email_string_search.email_string_search(content) == ["club@clubs.edu"]


def test_email_string_search_deduplicates_case_insensitively_in_source_order():
    content = "A@clubs.edu, b@clubs.edu, a@CLUBS.EDU"

    assert email_string_search.email_string_search(content) == [
        "A@clubs.edu",
        "b@clubs.edu",
    ]


def test_email_string_search_filters_common_false_positives():
    content = (
        "logo@2x.png git@github.com:org/repo "
        "https://user:pw@example.edu/path placeholder@example.com"
    )

    assert email_string_search.email_string_search(content) == []


@pytest.mark.parametrize(
    "address",
    [
        "a" * 65 + "@example.org",
        "user@localhost",
        "user@example.c",
        "user@-example.org",
        "user@example-.org",
    ],
)
def test_email_string_search_rejects_invalid_addresses(address):
    assert email_string_search.email_string_search(address) == []


def test_email_string_search_accepts_maximum_local_part_length():
    address = "a" * 64 + "@clubs.edu"

    assert email_string_search.email_string_search(address) == [address]


def test_email_string_search_accepts_unicode_idn_addresses():
    assert email_string_search.email_string_search("müller@exämple.de") == [
        "müller@exämple.de"
    ]
