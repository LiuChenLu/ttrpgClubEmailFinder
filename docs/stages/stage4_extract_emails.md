# Stage 4 - `extract_emails.py`

**Input:** page content from kept search results associated with the most
recent result-bearing Stage 1 run per requested unitid, with institution names,
aliases, and current Stage 2b institution certainty.

**Output:** an in-memory list of `PageContent` values. The
[`email_string_search.py`](../../email_string_search.py) helper module extracts
candidate addresses from one text string without writing to the database.
[`contact_form_search.py`](../../contact_form_search.py) detects likely contact
forms without making network requests. The CLI runs both helpers once per
loaded page and reports how many pages contain email, likely contain a contact
form, and contain either kind of contact information. It also prints up to 10
found email addresses with their source URLs for debugging; results are not
persisted.

The contact-form helper detects raw form tags, hosted form-vendor links, runs
of field labels, required-field markers, standalone submit buttons,
consent/CAPTCHA boilerplate, contact-intent headings, whitespace holes directly
below headings, and form-filling calls to action outside fenced and inline
Markdown code. It returns a list of `ContactFormSignal` enum values.
`contact_form_likely()` scores each distinct signal once and returns whether
the total reaches 4; a missing contact method adds evidence only when a
contact-intent heading is present.

Run it with `--db` and the required `--unitids-file` option:

```bash
python extract_emails.py --db data/database.sqlite --unitids-file data/random_sample.csv
```

The database is opened read-only and is not migrated. Results are collected
from the most recent Stage 1 run that has saved result associations for each
requested unitid. Runs with no associated results (for example, cache-hit
runs) do not replace the prior result-bearing run. Associations use each
result's first search and later saved snippets. Each result must have a valid
Stage 2a decision. Results discarded by 2a are skipped without requiring a 2b
decision; results kept by 2a must also have a valid current 2b decision.
Missing or invalid required decisions raise an error. Results discarded by 2b
and results with blank content are skipped.

If a rendered page is available, its content is preferred; otherwise the
Stage 1 `result_raw_content` is used. Returned content is held in memory after
the database connection closes.

`email_string_search.py` normalizes a scratch copy of its input, searches plain
text and supported Markdown/HTML mailto forms, and combines regex and
delimiter-scan candidates. It recognizes bracketed and bare `at`/`dot` tokens
(including localized terms), spaced-out email characters, a `#` in an address
when accompanied by a “replace # with @” hint, known `NOSPAM` domain markers,
and explicit `user: ..., domain: ...` text. It also decodes Cloudflare
`/cdn-cgi/l/email-protection#...` payloads, Unicode addresses, and reversed
text. Results are returned in source order, deduplicated case-insensitively
while preserving the first spelling. Structural validation rejects malformed
candidates, placeholders, URL userinfo, SSH remotes, and common image-file
suffixes; percent escapes are decoded across the scratch copy only.

The CLI's page count is the number of loaded pages for which
`email_string_search` returns a non-empty list. It does not count individual
addresses. The diagnostic list contains at most the first 10 matches across
pages in page order, with source URLs; an address found on multiple pages may
appear more than once.

For pages with at least one extracted email and current institution certainty
`probable`, Stage 4 calls
[`check_page_content_for_institution_match.py`](../../check_page_content_for_institution_match.py)
against the page text and that unitid's institution name and aliases. The CLI
reports how many of those pages did not contain a matching name or alias;
pages without usable institution terms are not counted as mismatches. It also
prints the first URL for up to five distinct institutions with mismatching
pages, to help debug those cases.
