# This processes data from IPEDS.
# It reads the data from "./data/ipeds/IPEDS_2024-25_Provisional/IPEDS202425.accdb".
# It writes one row per university campus to the `institutions` table of the
# database, kept or not, with the reason when it is not kept.

from pathlib import Path
import argparse
import json
import pandas as pd
import subprocess
import io
import re
import sqlite3
from math import radians, sin, cos, asin, sqrt

import db
from config import (
    EXCLUDED_INSTITUTION_NAMES_PATH,
    HARTFORD_LATITUDE,
    HARTFORD_LONGITUDE,
    IPEDS_DB_PATH,
    IPEDS_ENROLLMENT_TABLE as ENROLLMENT_TABLE,
    IPEDS_HD_TABLE as HD_TABLE,
    IPEDS_SIZE_COLUMN as SIZE_COLUMN,
    KEYWORD_SIZE_MAXIMUM,
    SIZE_MINIMUMS,
    load_word_list,
)
from normalize_text import normalize_text, normalize_url
from schema import (
    INSTITUTION_REASON_ADMIN_UNIT,
    INSTITUTION_REASON_INACTIVE,
    INSTITUTION_REASON_MISSING_FROM_SOURCE,
    INSTITUTION_REASON_NOT_EDU,
    INSTITUTION_REASON_SMALL_FOR_LEVEL,
    INSTITUTION_REASON_TRADE_KEYWORD_SMALL,
)
from stage_cli import add_database_arguments
from url_parsing_utils import extract_host

INPUT_DATA_PATH = Path(IPEDS_DB_PATH)

# The columns `process_ipeds` returns: the `institutions` table's columns except
# `run_id`, which is only known once the run is recorded.
INSTITUTION_COLUMNS = [
    "unitid", "institution_name", "aliases", "official_website", "city",
    "miles_to_hartford", "kept", "exclusion_reason",
]


def distance(lat1, lon1, lat2, lon2):
    R = 3958.8  # Earth radius in miles

    lat1, lon1, lat2, lon2 = map(radians, [lat1, lon1, lat2, lon2])

    dlat = lat2 - lat1
    dlon = lon2 - lon1

    a = sin(dlat / 2)**2 + cos(lat1) * cos(lat2) * sin(dlon / 2)**2
    c = 2 * asin(sqrt(a)) 

    return R * c


def is_edu(url):
    if pd.isna(url):
        return False
    host = extract_host(url)
    return host is not None and host.endswith(".edu")


def normalize_aliases(aliases):
    """Normalize IPEDS aliases to pipe-delimited values."""
    if pd.isna(aliases):
        return ""

    parts = re.split(r"(?:[;,|/]|[\t\r\n\f\v]+| {2,})+", str(aliases))
    return "|".join(alias.strip() for alias in parts if alias.strip())


def read_ipeds():
    """Load institution data and merge FTE enrollment by UNITID."""
    hd = read_ipeds_table(HD_TABLE)
    enrollment = read_ipeds_table(ENROLLMENT_TABLE)
    if SIZE_COLUMN not in enrollment.columns:
        raise ValueError(
            f"{SIZE_COLUMN} not in {ENROLLMENT_TABLE}; "
            f"columns: {list(enrollment.columns)}"
        )

    columns = [
        "UNITID", "INSTNM", "IALIAS", "CITY", "LONGITUD", "LATITUDE",
        "WEBADDR", "CYACTIVE", "SECTOR", "ICLEVEL",
    ]
    return hd[columns].merge(
        enrollment[["UNITID", SIZE_COLUMN]], on="UNITID", how="left"
    )


def read_ipeds_table(table):
    """Export an IPEDS table with quoted fields parsed by pandas."""
    completed = subprocess.run(
        ["mdb-export", "--null", "", str(INPUT_DATA_PATH), table],
        check=True,
        capture_output=True,
        text=True,
    )
    result = pd.read_csv(io.StringIO(completed.stdout), low_memory=False)
    result.columns = result.columns.str.upper()
    return result




def _none_if_na(value):
    return None if pd.isna(value) else value


def _alias_list(aliases):
    """The official IPEDS aliases as a list, in IPEDS order, normalized."""
    return [
        normalize_text(alias)
        for alias in normalize_aliases(aliases).split("|")
        if alias
    ]


def process_ipeds(df):
    """Turn the IPEDS dataframe into one row per campus, kept or not.

    Rows have the columns in INSTITUTION_COLUMNS. A row that matches an
    exclusion rule is still returned, with `kept` 0 and the first matching rule
    (in the order of schema.INSTITUTION_EXCLUSION_REASONS) as its reason, so
    that later tables can keep pointing at it. A missing value is a pandas NA;
    `write_institutions` stores it as NULL.
    """
    result = df.copy()

    result["UNITID"] = pd.to_numeric(result["UNITID"], errors="coerce")
    result["LONGITUD"] = pd.to_numeric(result["LONGITUD"], errors="coerce")
    result["LATITUDE"] = pd.to_numeric(result["LATITUDE"], errors="coerce")
    result["CYACTIVE"] = pd.to_numeric(result["CYACTIVE"], errors="coerce")
    result["SECTOR"] = pd.to_numeric(result["SECTOR"], errors="coerce")
    result["ICLEVEL"] = pd.to_numeric(result["ICLEVEL"], errors="coerce")
    size = pd.to_numeric(result[SIZE_COLUMN], errors="coerce")
    size = size.where(size >= 0)
    result[SIZE_COLUMN] = size
    result["IALIAS"] = result["IALIAS"].map(normalize_aliases)

    # A row without a unitid can't be a primary key.
    result = result[result["UNITID"].notna()].copy()
    size = result[SIZE_COLUMN]

    excluded_terms = load_word_list(EXCLUDED_INSTITUTION_NAMES_PATH)
    if excluded_terms:
        pattern = r"\b(?:" + "|".join(map(re.escape, excluded_terms)) + r")\b"
        institution_names = (
            result["INSTNM"].fillna("").astype(str)
            + " "
            + result["IALIAS"].fillna("").astype(str)
        )
        keyword_hit = institution_names.str.contains(
            pattern, case=False, regex=True, na=False
        )
    else:
        keyword_hit = pd.Series(False, index=result.index)

    # In the order of schema.INSTITUTION_EXCLUSION_REASONS.
    rules = {
        INSTITUTION_REASON_INACTIVE: result["CYACTIVE"] != 1,
        INSTITUTION_REASON_ADMIN_UNIT: result["SECTOR"] == 0,
        INSTITUTION_REASON_NOT_EDU: ~result["WEBADDR"].map(is_edu),
        INSTITUTION_REASON_SMALL_FOR_LEVEL: size < result["ICLEVEL"].map(SIZE_MINIMUMS),
        INSTITUTION_REASON_TRADE_KEYWORD_SMALL: keyword_hit & (size < KEYWORD_SIZE_MAXIMUM),
    }
    reason = pd.Series(None, index=result.index, dtype=object)
    for name, mask in rules.items():
        reason[reason.isna() & mask] = name
    for name in rules:
        count = int((reason == name).sum())
        if count:
            print(f"Excluding {count} institution(s): {name}")
    print(f"Keeping {int(reason.isna().sum())} of {len(result)} institutions")

    coords_mask = result["LONGITUD"].notna() & result["LATITUDE"].notna()
    result["DISTANCE"] = pd.NA
    result.loc[coords_mask, "DISTANCE"] = result.loc[coords_mask].apply(
        lambda row: distance(
            row["LATITUDE"],
            row["LONGITUD"],
            HARTFORD_LATITUDE,
            HARTFORD_LONGITUDE,
        ),
        axis=1,
    )
    result = result.sort_values(
        ["DISTANCE", "UNITID"], na_position="last", kind="mergesort"
    )
    reason = reason.loc[result.index]

    return pd.DataFrame(
        {
            "unitid": result["UNITID"].astype(int),
            "institution_name": result["INSTNM"].map(
                lambda v: normalize_text(_none_if_na(v))
            ),
            "aliases": result["IALIAS"].map(
                lambda v: json.dumps(_alias_list(v), ensure_ascii=False)
            ),
            "official_website": result["WEBADDR"].map(
                lambda v: normalize_url(_none_if_na(v))
            ),
            "city": result["CITY"].map(lambda v: normalize_text(_none_if_na(v))),
            "miles_to_hartford": result["DISTANCE"].map(
                lambda v: None if pd.isna(v) else float(v)
            ),
            "kept": reason.isna().astype(int),
            "exclusion_reason": reason.map(_none_if_na),
        },
        columns=INSTITUTION_COLUMNS,
    )


def write_institutions(conn, institutions, run_id):
    """Save `process_ipeds` rows to the `institutions` table in one transaction.

    A unitid already in the table is updated in place, never deleted and
    re-inserted, because other tables point at it. A stored unitid that is no
    longer in `institutions` is marked `missing_from_source`, so it is never
    searched again but its rows stay valid. Returns (rows written, rows marked
    missing).
    """
    columns = INSTITUTION_COLUMNS[1:]
    rows = [
        (
            int(unitid),
            run_id,
            *(
                None if pd.isna(value) else value
                for value in values
            ),
        )
        for unitid, *values in institutions[INSTITUTION_COLUMNS].itertuples(index=False)
    ]
    assignments = ", ".join(f"{c} = excluded.{c}" for c in ["run_id", *columns])
    with conn:
        conn.executemany(
            f"INSERT INTO institutions (unitid, run_id, {', '.join(columns)})"
            f" VALUES ({', '.join('?' for _ in range(len(columns) + 2))})"
            f" ON CONFLICT(unitid) DO UPDATE SET {assignments}",
            rows,
        )
        current = {row[0] for row in rows}
        stored = {r[0] for r in conn.execute("SELECT unitid FROM institutions")}
        missing = sorted(stored - current)
        conn.executemany(
            "UPDATE institutions SET kept = 0, exclusion_reason = ?, run_id = ?"
            " WHERE unitid = ?",
            [(INSTITUTION_REASON_MISSING_FROM_SOURCE, run_id, unitid) for unitid in missing],
        )
    return len(rows), len(missing)


def main(argv=None, conn=None, read=read_ipeds):
    parser = argparse.ArgumentParser(description="Stage 0: build the institutions table.")
    add_database_arguments(parser)
    args = parser.parse_args(argv)

    institutions = process_ipeds(read())
    owns_connection = conn is None
    conn = conn or db.connect(args.database_path)
    try:
        run_id = db.start_run(
            conn, "0", {"ipeds_db": str(INPUT_DATA_PATH)}, note=args.note
        )
        written, missing = write_institutions(conn, institutions, run_id)
        db.finish_run(conn, run_id)
    finally:
        if owns_connection:
            conn.close()
    print(f"Wrote {written} institutions; marked {missing} missing from source")


if __name__ == '__main__':
    main()
