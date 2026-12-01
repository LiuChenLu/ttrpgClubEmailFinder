# Stage 4 - `extract_emails.py`

**Input:** page content from kept search results associated with the most
recent result-bearing Stage 1 run per requested unitid.

**Output:** an in-memory list of `PageContent` values. This loader does not
write to the database or extract emails yet.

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
