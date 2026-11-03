# Stage 0 — `build_institution_dataset.py`

**Output:** the `institutions` table of `data/database.sqlite` (columns in
[`data_flow.md`](../data_flow.md#database-tables)).

```bash
python build_institution_dataset.py [--db data/database.sqlite] [--note "text"]
```

Pulls only the relevant columns from the IPEDS database and writes one row per
institution to the table, **kept or not**: a row that matches a filter below has
`kept = 0` and the first matching rule in `exclusion_reason`
(`schema.INSTITUTION_EXCLUSION_REASONS`). This is the seed list every later stage
iterates over (Stage 1 will search the rows with `kept = 1`) — mistakes here
propagate through the whole pipeline.

A rerun updates rows in place and never deletes one, because other tables point
at `unitid`. A stored `unitid` that is no longer in the IPEDS file is marked
`kept = 0`, `exclusion_reason = 'missing_from_source'`. Each run is one
transaction and is recorded in `run`. Text goes through
`normalize_text.normalize_text` (and the website through `normalize_url`) before
it is stored.

## Things to get right at this stage

- **Multi-campus systems** (SUNY, UC, Penn State, etc.) — keep each campus as
  its own row with its own name.
- **`WEBADDR` is captured but is not a reliable domain filter downstream.** It's
  IPEDS's "official site" column, but club pages routinely live off that domain
  — on vendor platforms, subdomains, or elsewhere. Keep the column (it's still a
  useful signal since sometimes club pages are hosted on webaddr for smaller
  institutions). Full reasoning on why, and what Stage 1 does instead, is in
  [stage1_fetch_candidates.md](stage1_fetch_candidates.md).
- **Filtering out institutions that likely do not have a TTRPT club.** Filtering
  is coarsely tuned according to the following rules, which cuts the number of
  institutions by about 50%. If an institution matches any of these rules, it is
  marked not kept (the reason is the first rule that matches, in this order). Negative FTE values are treated as missing; missing FTE does not
  trigger a size-based rule.
  - Inactive: CYACTIVE is not 1.
  - Administrative unit: SECTOR is 0.
  - Not .edu: the website host does not end in .edu.
  - Too small for its level: FTE is below the threshold:
    - 300 for level 1 (schools offering 4 or more year programs)
    - 750 for level 2 (schools offering at least 2 but less than 4 years,
      usually community and associate-degree schools)
    - 10,000 for level 3 (schools offering less than 2 year programs, usually
      short term certificate or vocational schools). The threshold for level 3
      is set such that we filter all level 3 institutions.
  - Trade or religion related name and small: the institution name or an IPEDS
    alias matches a keyword from excluded_institution_names.txt and FTE is below
    1,500.

IPEDS's `IALIAS` value is normalized into the `aliases` column as a JSON list in
IPEDS order. Semicolons, commas, pipes, slashes, non-space whitespace
characters, and runs of two or more ordinary spaces separate aliases; a single
ordinary space remains within multi-word aliases. The column holds only official
IPEDS aliases: the generated shortened names (`generated_aliases`) are gone,
because nothing read them except the excluded-name check below, and that check
keeps the same 2,815 institutions without them. The excluded-name keyword check
matches the institution name and the official aliases.

No open gaps specific to this stage are tracked yet — if you find one, add it
here rather than burying it in a commit message.
