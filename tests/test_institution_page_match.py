import check_page_content_for_institution_match as page_match


def test_matches_institution_name_case_insensitively():
    result = page_match.check_page_content_for_institution_match(
        "Welcome to THE EXAMPLE COLLEGE student club page.",
        institution_name="Example College",
        aliases=[],
    )

    assert result.status == "matched"
    assert result.matched_term == "Example College"


def test_matches_a_known_alias():
    result = page_match.check_page_content_for_institution_match(
        "Contact the Example U gaming club.",
        institution_name="Example University",
        aliases=["Example U", "EU"],
    )

    assert result.status == "matched"
    assert result.matched_term == "Example U"


def test_does_not_match_a_term_inside_a_longer_word():
    result = page_match.check_page_content_for_institution_match(
        "Yorktown College hosts the gaming club.",
        institution_name="York College",
        aliases=[],
    )

    assert result.status == "not_matched"
    assert result.matched_term is None


def test_normalizes_whitespace_in_names_and_page_text():
    result = page_match.check_page_content_for_institution_match(
        "Welcome to Example\tCollege's club page.",
        institution_name="Example  College",
        aliases=[],
    )

    assert result.status == "matched"
    assert result.matched_term == "Example  College"


def test_reports_not_matched_when_no_term_occurs():
    result = page_match.check_page_content_for_institution_match(
        "A tabletop gaming club meets on campus.",
        institution_name="Example College",
        aliases=["Example U"],
    )

    assert result.status == "not_matched"
    assert result.matched_term is None


def test_reports_not_evaluable_without_any_institution_terms():
    result = page_match.check_page_content_for_institution_match(
        "A tabletop gaming club meets on campus.",
        institution_name=None,
        aliases=[],
    )

    assert result.status == "not_evaluable"
    assert result.matched_term is None
