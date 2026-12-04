import socket

import pytest


def _signal_names(markdown):
    import contact_form_search

    return {
        getattr(signal, "value", str(signal))
        for signal in contact_form_search.contact_form_search(markdown)
    }


@pytest.mark.parametrize(
    ("markdown", "signal"),
    [
        pytest.param("<form action='/contact'>", "raw_html", id="raw_form_lowercase"),
        pytest.param("<FORM action='/contact'>", "raw_html", id="raw_form_uppercase"),
        pytest.param("<input type='text'>", "raw_html", id="raw_input_lowercase"),
        pytest.param("<INPUT type='text'>", "raw_html", id="raw_input_uppercase"),
        pytest.param(
            "[Fill this out](https://docs.google.com/forms/d/e/123/viewform)",
            "vendor_link",
            id="vendor_google_forms_link",
        ),
        pytest.param(
            "<iframe src='https://forms.gle/abc123'></iframe>",
            "vendor_link",
            id="vendor_forms_gle_iframe",
        ),
        pytest.param(
            "First Name\\*\n**Email**\nEMAIL:",
            "label_run",
            id="label_run_normalizes_markdown",
        ),
        pytest.param(
            "First Name\nEmail\nPhone",
            "label_run",
            id="label_run_plain_labels",
        ),
        pytest.param("Email\\*", "required_marker", id="required_marker_known_label"),
        pytest.param("Submit", "button_line", id="button_line_submit"),
        pytest.param(
            "By submitting this form, you agree to receive updates.",
            "consent_or_captcha",
            id="consent_submitting_agreement",
        ),
        pytest.param(
            "Message and data rates may apply.",
            "consent_or_captcha",
            id="consent_sms_rates",
        ),
        pytest.param(
            "This site is protected by reCAPTCHA and the Google Privacy Policy applies.",
            "consent_or_captcha",
            id="consent_recaptcha_notice",
        ),
        pytest.param("I’m not a robot", "consent_or_captcha", id="consent_curly_robot"),
        pytest.param("## Contact Us", "heading_intent", id="heading_atx_contact_us"),
        pytest.param(
            "Request Information\n====================",
            "heading_intent",
            id="heading_setext_request_information",
        ),
        pytest.param("Please fill out the form below.", "cta_phrase", id="cta_fill_out_form"),
        pytest.param("We’ll be in touch.", "cta_phrase", id="cta_curly_apostrophe"),
        pytest.param("## Contact Us\n \nDetails follow.", "whitespace_hole", id="hole_whitespace_only"),
        pytest.param("## Contact Us\n\u00a0\nDetails follow.", "whitespace_hole", id="hole_nbsp_only"),
        pytest.param("## Contact Us\n\n\nDetails follow.", "whitespace_hole", id="hole_two_blank_lines"),
    ],
)
def test_signal_fires(markdown, signal):
    assert signal in _signal_names(markdown)


@pytest.mark.parametrize(
    ("markdown", "signal"),
    [
        pytest.param(
            "```html\n<form action='/contact'>\n```",
            "raw_html",
            id="raw_form_in_fenced_code",
        ),
        pytest.param(
            "```html\n<INPUT type='text'>\n```",
            "raw_html",
            id="raw_input_in_fenced_code",
        ),
        pytest.param("Example: `<form action='/contact'>`", "raw_html", id="raw_form_in_inline_code"),
        pytest.param("Example: `<INPUT type='text'>`", "raw_html", id="raw_input_in_inline_code"),
        pytest.param(
            '<iframe src="https://www.youtube.com/embed/abc"></iframe>',
            "vendor_link",
            id="vendor_youtube_iframe",
        ),
        pytest.param(
            "[Notes](https://docs.google.com/document/d/123/edit)",
            "vendor_link",
            id="vendor_wrong_path_google_doc",
        ),
        pytest.param(
            "Google Forms is mentioned here, but there is no form link.",
            "vendor_link",
            id="vendor_name_in_prose",
        ),
        pytest.param(
            "[Continue](https://example.org/?next=https://forms.gle/abc)",
            "vendor_link",
            id="vendor_name_in_query_string",
        ),
        pytest.param(
            "[Form](https://notjotform.com/forms/123)",
            "vendor_link",
            id="vendor_lookalike_host",
        ),
        pytest.param("First Name\nEmail", "label_run", id="label_run_only_two_labels"),
        pytest.param(
            "First Name: Alice\nEmail: alice@example.org\nPhone: 555-0100",
            "label_run",
            id="label_run_contact_block_with_values",
        ),
        pytest.param(
            "- First Name\n- Email\n- Phone",
            "label_run",
            id="label_run_bullet_list",
        ),
        pytest.param(
            "| First Name | Email | Phone |\n| --- | --- | --- |",
            "label_run",
            id="label_run_table",
        ),
        pytest.param("Required fields are marked with an asterisk.", "required_marker", id="required_marker_footnote"),
        pytest.param("[Submit](https://example.org/submit)", "button_line", id="button_line_is_a_link"),
        pytest.param("How to add reCAPTCHA to your website.", "consent_or_captcha", id="consent_bare_recaptcha_word"),
        pytest.param(
            "## Contacts and Alliances",
            "heading_intent",
            id="heading_word_boundary",
        ),
        pytest.param(
            "Please contact us if you have questions.",
            "heading_intent",
            id="heading_body_sentence_not_a_heading",
        ),
        pytest.param(
            "```md\n## Contact Us\n```",
            "heading_intent",
            id="heading_in_code_fence",
        ),
        pytest.param("## Contact Us\n\nDetails follow.", "whitespace_hole", id="hole_single_blank_line"),
        pytest.param(
            "A section\n \nDetails follow.",
            "whitespace_hole",
            id="hole_not_under_heading",
        ),
        pytest.param(
            "## Contact Us\nDetails\n \nMore details.",
            "whitespace_hole",
            id="hole_not_directly_under_heading",
        ),
    ],
)
def test_signal_stays_quiet(markdown, signal):
    assert signal not in _signal_names(markdown)


def test_contact_lenses_heading_is_not_intent():
    assert "heading_intent" not in _signal_names("## Contact Lenses")


@pytest.mark.parametrize(
    ("markdown", "expected"),
    [
        pytest.param("<form></form>", True, id="raw_html_alone"),
        pytest.param("First Name\nLast Name\nEmail", True, id="label_run_alone"),
        pytest.param(
            "[Form](https://docs.google.com/forms/d/e/123/viewform)",
            False,
            id="vendor_link_alone",
        ),
        pytest.param(
            "By submitting, you agree to receive updates.",
            False,
            id="consent_alone",
        ),
        pytest.param("## Contact Us", False, id="heading_and_absence_alone"),
        pytest.param(
            "## Contact Us\nPlease fill out the form below.",
            True,
            id="heading_cta_and_absence",
        ),
        pytest.param(
            "## Contact Us\nSubmit\nEmail: club@example.edu",
            False,
            id="contact_method_prevents_absence_weight",
        ),
        pytest.param(
            "## Contact Us\n## Contact Us",
            False,
            id="repeated_heading_counts_once",
        ),
        pytest.param("```html\n<form></form>\n```", False, id="form_in_fenced_code"),
        pytest.param("`<form></form>`", False, id="form_in_inline_code"),
    ],
)
def test_contact_form_likely(markdown, expected):
    import contact_form_search

    assert contact_form_search.contact_form_likely(markdown) is expected


@pytest.mark.parametrize(
    ("markdown", "expected"),
    [
        pytest.param(
            "## Contact Us\nSubmit\n```text\nclub@example.edu\n```",
            True,
            id="email_in_fenced_code_does_not_count",
        ),
        pytest.param(
            "## Contact Us\nSubmit\n`club@example.edu`",
            True,
            id="email_in_inline_code_does_not_count",
        ),
        pytest.param(
            "## Contact Us\nSubmit\n[Email](mailto:club@example.edu?subject=club)",
            False,
            id="mailto_link_counts_as_contact",
        ),
        pytest.param(
            "## Contact Us\nSubmit\n[Call](tel:+15550100)",
            False,
            id="tel_link_counts_as_contact",
        ),
    ],
)
def test_contact_form_likely_ignores_code_for_contact_method(markdown, expected):
    import contact_form_search

    assert contact_form_search.contact_form_likely(markdown) is expected


def test_contact_form_search_is_pure_and_deterministic(monkeypatch):
    import contact_form_search

    def blocked(*_args, **_kwargs):
        raise AssertionError("contact_form_search must not use the network")

    monkeypatch.setattr(socket, "socket", blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)
    markdown = "## Contact Us\n \nPlease fill out the form below."

    assert contact_form_search.contact_form_search(
        markdown
    ) == contact_form_search.contact_form_search(markdown)


@pytest.mark.parametrize(
    ("clean", "noisy"),
    [
        pytest.param(
            "## Contact Us\nPlease fill out the form below.",
            "## CONTACT US\r\nPlease fill out the form below.   ",
            id="crlf_caps_trailing_spaces",
        ),
        pytest.param(
            "## Contact Us\nWe’ll be in touch.",
            "## Contact Us\nWe’ll\u00a0be\u200b in touch.  ",
            id="nbsp_zero_width_curly_apostrophe",
        ),
    ],
)
def test_surface_noise_does_not_change_the_signals(clean, noisy):
    assert _signal_names(clean) == _signal_names(noisy)


@pytest.mark.timeout(2)
@pytest.mark.parametrize(
    "markdown",
    [
        pytest.param("x" * 200_000, id="long_line"),
        pytest.param("Submit" + " " * 100_000, id="submit_with_long_trailing_space"),
        pytest.param("\n".join(["Email"] * 20_000), id="many_label_lines"),
        pytest.param("[[[[[[[[[[[[[[", id="unclosed_brackets"),
        pytest.param("<form " * 20_000, id="many_form_tags"),
        pytest.param("## Contact Us\n" + "x" * 200_000, id="heading_and_long_run"),
    ],
)
def test_hostile_input_finishes_quickly(markdown):
    import contact_form_search

    contact_form_search.contact_form_search(markdown)
