#!/usr/bin/env python3
"""Repair the HCD APR Table A2 export and count each stage in its date year.

The structural loader repairs malformed CSV records before workbook upserts
recover truncated rows from their original Table A2 worksheets. The stage
engine then resolves eligible filings, identity, cell ownership and project
totals before writing the cleaned CSV, possible typos and cleaning summary.
The optional verification CSV records the original row position and filed
values of each change. The optional prefilter CSV copies the frame after
structural repair and workbook upserts, before filing-year and stage rules.
"""

import codecs
import csv
import functools
import io
import itertools
import json
import tempfile
from array import array
from datetime import datetime
from decimal import Decimal, InvalidOperation
from itertools import chain, combinations, product
import re
import shutil
import warnings
from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import NamedTuple
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv

# Freed Arrow buffers go back to the OS at once; the default pool (mimalloc) keeps ~300 MB of them.
pa.set_memory_pool(pa.system_memory_pool())

warnings.filterwarnings("ignore", category=UserWarning, module="openpyxl")

_THIS_DIR = Path(__file__).resolve().parent
# This script and the .xlsm workbooks live in data-cleanup/; the CSV data it reads and
# writes lives at the repo root, where every downstream consumer expects it.
_REPO_ROOT = _THIS_DIR.parent


# ---- Stage columns and valid years ----------------------------------------------------------------
# The stage columns, the valid reporting years and the one definition of an active stage cell, used by
# every stage. `maps/build_maps.py`, `workbook_rows_missing.py`, `run_form_schema_p2.py`,
# `dictionary_schema.py` and the tests read these names from this script.

# The income tiers of the 2025 APR form, as (workbook field code, CSV column code), from the entitlement
# stage's front to its back. The cleaner's mapping loop, `stage_tier_cols` and the charts' VLI+ fold read this.
A2_TIER_CODES = (("aLow", "ACUTELY_LOW"), ("eLow", "EXTREMELY_LOW"), ("vLow", "VLOW"), ("Low", "LOW"), ("Mod", "MOD"))
STAGE_PREFIXES = ("", "BP_", "CO_")
# Reporting years the cleaned file keeps. The single source: maps/build_maps.py imports it and derives YEARS.
VALID_YEARS = range(2018, 2026)
# The stage totals: entitlement, building permit, certificate of occupancy (other forms of readiness).
PHASE_APR_COLS = ["NO_ENTITLEMENTS", "NO_BUILDING_PERMITS", "NO_OTHER_FORMS_OF_READINESS"]

_DATE_CHECK_CONFIG = [
    ('BP_ISSUE_DT1', 'NO_BUILDING_PERMITS', "ISS_DATE mismatch"),
    ('ENT_APPROVE_DT1', 'NO_ENTITLEMENTS', "ENT_DATE mismatch"),
    ('CO_ISSUE_DT1', 'NO_OTHER_FORMS_OF_READINESS', "CO_DATE mismatch"),
]
DATE_COLS = tuple(c for c, _, _ in _DATE_CHECK_CONFIG)
_DATE_COL_OF = {count: date for date, count, _ in _DATE_CHECK_CONFIG}
STAGES = {stage: (prefix, _DATE_COL_OF[count], count)
          for stage, prefix, count in zip(("entitlement", "permit", "completion"), STAGE_PREFIXES, PHASE_APR_COLS)}


def stage_tier_cols(header):
    """{stage prefix: the income-tier columns the header has}: `{p}{tier}_INCOME_{DR,NDR}` for every tier of
    `A2_TIER_CODES`, then `{p}ABOVE_MOD_INCOME`. The stage totals are `PHASE_APR_COLS`."""
    present = set(header)
    return {p: [c for c in (*(f"{p}{apr}_INCOME_{part}" for _, apr in A2_TIER_CODES for part in ("DR", "NDR")),
                            f"{p}ABOVE_MOD_INCOME") if c in present]
            for p in STAGE_PREFIXES}


def _cell_values(frame):
    """Every cell as text, a missing cell as None (text can never equal None, so NA != "")."""
    values = frame.astype(object).astype(str).to_numpy(dtype=object)
    values[frame.isna().to_numpy()] = None
    return values


def _is_finite_integral(number):
    """True for a finite Decimal with no fractional part (3, 3.0, -2); False for 3.5, NaN, Infinity."""
    return number.is_finite() and number == number.to_integral_value()


def extract_year_from_date(val):
    """Extract year from date string. Returns year as int or None if invalid/empty."""
    if pd.isna(val):
        return None
    v = str(val).strip()
    if not v or v in ("nan", "None"):
        return None
    if '-' in v and len(v) >= 10 and v[:4].isdigit():
        return int(v[:4])
    if '/' in v and len(parts := v.split('/')) == 3 and len(parts[2]) == 4 and parts[2].isdigit():
        return int(parts[2])
    return None


def safe_int(val):
    """Convert value to int, returning None if not numeric."""
    if pd.isna(val):
        return None
    try:
        return int(val)
    except (ValueError, TypeError):
        return None


def _per_distinct_value(columns, function):
    """`function(*cells)` for every row as an object array, evaluated once per distinct row of `columns` (one column,
    or a tuple of equal-length columns). A missing cell is one value, `pd.NA`, and `function` sees `pd.NA` only when
    some cell is missing. Values `pd.factorize` puts in one class (`1`, `1.0`, `True`) are one input."""
    if not isinstance(columns, tuple):
        codes, uniques = pd.factorize(columns)
        results = np.empty(len(uniques) + 1, dtype=object)
        for i, value in enumerate(uniques):
            results[i] = function(value)
        if (codes < 0).any():
            results[-1] = function(pd.NA)              # code -1 (missing) selects the last entry
        return results[codes]
    factorized = [pd.factorize(column) for column in columns]
    rows, inverse = np.unique(np.stack([codes for codes, _ in factorized], axis=1), axis=0, return_inverse=True)
    results = np.empty(len(rows), dtype=object)
    for i, row in enumerate(rows):
        results[i] = function(*(pd.NA if c < 0 else uniques[c] for c, (_, uniques) in zip(row, factorized)))
    return results[inverse.reshape(-1)]


def _safe_int_array(series):
    """`safe_int` of every cell as (values, valid): int64 values and a mask of cells that convert."""
    if series.dtype == "Int64":
        return series.fillna(0).to_numpy(dtype=np.int64), series.notna().to_numpy()
    converted = _per_distinct_value(series, safe_int)
    valid = np.array([v is not None for v in converted], dtype=bool)
    return np.array([0 if v is None else v for v in converted], dtype=np.int64), valid


def _stage_active_cells(df, date_col, count_col, year_ok):
    """The one definition of an active stage cell, for every row at once: (active, date_year), two arrays.
    A stage is active when its count is a positive integer, its date has a recognizable year and the row
    has an integer YEAR (`year_ok`); `date_year` is that year (0 where the date has none)."""
    count, count_ok = _safe_int_array(df[count_col])
    date_year = _per_distinct_value(df[date_col], extract_year_from_date)
    date_ok = np.array([v is not None for v in date_year], dtype=bool)
    date_year = np.array([0 if v is None else v for v in date_year], dtype=np.int64)
    return year_ok & count_ok & (count > 0) & date_ok, date_year


def _date_phase_status(df):
    """Classify date-year alignment across all active phases, for every row at once.

    Returns (has_mismatch, has_match, first_label): two boolean arrays and, per row, the label of the
    first mismatching phase in `_DATE_CHECK_CONFIG` order ("" when none). A row should only be dropped
    when has_mismatch and not has_match, i.e. no active phase has a date matching the reporting year.
    The phases are `_stage_active_cells`; a row without an integer YEAR has no active phase.
    """
    n = len(df)
    year, year_ok = _safe_int_array(df["YEAR"])
    has_mismatch, has_match = np.zeros(n, dtype=bool), np.zeros(n, dtype=bool)
    first_label = np.full(n, "", dtype=object)
    for date_col, count_col, label in _DATE_CHECK_CONFIG:
        if date_col not in df.columns or count_col not in df.columns:
            continue
        active, date_year = _stage_active_cells(df, date_col, count_col, year_ok)
        has_match |= active & (date_year == year)
        mismatch = active & (date_year != year)
        first_label[mismatch & ~has_mismatch] = label
        has_mismatch |= mismatch
    return has_mismatch, has_match, first_label


# ---- Per-case decisions: reading disambiguation_cases.json --------------------------------------------
# Entries match by raw side values as written, never by ordinal. Two entries with the same unordered
# sides, stage and verdict are one entry; the same sides with different verdicts raise ValueError naming
# both. Matching entries to records is the identity section's work: these readers see no records.

JSON_PATH = _THIS_DIR / "reference" / "disambiguation_cases.json"

SIDE_FIELDS = (
    "filing_year", "street_address", "apn", "jurs_tracking_id", "project_name",
    "unit_cat", "tenure", "stage_date", "stage_count", "notes",
)
VERDICTS = ("one_unit", "two_units", "project_unit_reconcile", "one_unit_concat_notes")
STAGE_WORDS = ("entitlement", "permit", "completion")
STAGE_CODES = {"ENT": "entitlement", "BP": "permit", "CO": "completion"}
EVIDENCE = "case_file"
COUNT_VERDICT = "count_from"
EACH_ROW_VERDICT = "each_row_counts"
STAGE_COUNTS_VERDICT = "stage_counts"
NON_PAIR_VERDICTS = (COUNT_VERDICT, EACH_ROW_VERDICT, STAGE_COUNTS_VERDICT)
SITE_FIELDS = ("filing_year", "street_address", "apn", "jurs_tracking_id", "unit_cat", "stage_date", "stage_count")
COUNT_SIDE_FIELDS = SIDE_FIELDS + ("src",)


def canonical_stage(stage):
    """Stage code (ENT, BP, CO) or word, returned as the canonical word."""
    if stage in STAGE_WORDS:
        return stage
    if stage in STAGE_CODES:
        return STAGE_CODES[stage]
    raise ValueError("unknown stage " + repr(stage))


def side_key(side):
    return tuple(side[f] for f in SIDE_FIELDS)


def json_identity(juris, stage, side_a, side_b):
    """Unordered: the same two records in either order give one identity."""
    return ("json", juris, canonical_stage(stage), frozenset((side_key(side_a), side_key(side_b))))


def entry_identity(entry):
    return json_identity(entry["juris"], entry["stage"], entry["case"], entry["partner"])


def _describe_case_identity(identity):
    return identity[1] + " " + identity[2] + " " + repr(sorted(identity[3]))


def collapse_entries(entries):
    """Returns (kept, removed). An entry whose identity and verdict were already seen is removed.
    The same identity with a different verdict raises ValueError naming both entries."""
    seen = {}
    kept, removed = [], []
    for e in entries:
        if e["verdict"] not in VERDICTS:
            raise ValueError("verdict not allowed: " + repr(e["verdict"]) + " in " + e["source"])
        ident = entry_identity(e)
        if ident in seen:
            verdict, source = seen[ident]
            if verdict != e["verdict"]:
                raise ValueError(
                    "contradictory verdicts for the same sides (" + _describe_case_identity(ident) + "): "
                    + verdict + " from " + source + " vs " + e["verdict"] + " from " + e["source"]
                )
            removed.append(e)
            continue
        seen[ident] = (e["verdict"], e["source"])
        kept.append(e)
    return kept, removed


def _read(json_path):
    with open(json_path, encoding="utf-8") as f:
        return json.load(f)


def _check_count_side(side, where):
    missing = [f for f in COUNT_SIDE_FIELDS if f not in side]
    if missing:
        raise ValueError("count_from side lacks " + ", ".join(missing) + " in " + where)
    if not isinstance(side["src"], int) or isinstance(side["src"], bool) or side["src"] < 1:
        raise ValueError("count_from src must be a 1-based record number, got " + repr(side["src"]) + " in " + where)


def parse_count_from(entries):
    """The `count_from` entries of `entries` (C6-18), checked for shape. An entry holds `juris`, `stage`,
    `counted` (one side), `copies` (a non-empty list of sides), `reason` and `source`; each side holds the
    SIDE_FIELDS and `src`. The counted record is never also a copy. Returns dicts with the stage as a word.
    Matching the sides to records is `match_count_from`'s work: the loader sees no records."""
    parsed = []
    for e in entries:
        if e["verdict"] != COUNT_VERDICT:
            continue
        where = e.get("source", "") or repr(e.get("juris"))
        for field in ("juris", "stage", "counted", "copies", "reason", "source"):
            if not e.get(field):
                raise ValueError("count_from entry lacks " + field + " in " + where)
        _check_count_side(e["counted"], where)
        for side in e["copies"]:
            _check_count_side(side, where)
        if e["counted"]["src"] in {side["src"] for side in e["copies"]}:
            raise ValueError("count_from counted record is also a copy in " + where)
        parsed.append({"juris": e["juris"], "stage": canonical_stage(e["stage"]), "counted": e["counted"],
                       "copies": list(e["copies"]), "reason": e["reason"], "source": e["source"]})
    return parsed


def load_count_from(json_path=JSON_PATH):
    return parse_count_from(_read(json_path))


def parse_each_row_counts(entries):
    """The `each_row_counts` entries of `entries`, checked for shape: `juris`, `stage`, `site` (the SITE_FIELDS as
    raw values), `rows` (a positive integer), `reason` and `source`. Every record of the jurisdiction whose raw
    fields equal `site` is one residence at that stage. Counting the matching records and comparing them with
    `rows` is `match_each_row_counts`'s work: the loader sees no records."""
    parsed = []
    for e in entries:
        if e["verdict"] != EACH_ROW_VERDICT:
            continue
        where = e.get("source", "") or repr(e.get("juris"))
        for field in ("juris", "stage", "site", "rows", "reason", "source"):
            if not e.get(field):
                raise ValueError("each_row_counts entry lacks " + field + " in " + where)
        missing = [f for f in SITE_FIELDS if f not in e["site"]]
        if missing:
            raise ValueError("each_row_counts site lacks " + ", ".join(missing) + " in " + where)
        if not isinstance(e["rows"], int) or isinstance(e["rows"], bool) or e["rows"] < 1:
            raise ValueError("each_row_counts rows must be a positive integer, got " + repr(e["rows"]) + " in " + where)
        parsed.append({"juris": e["juris"], "stage": canonical_stage(e["stage"]), "site": e["site"], "rows": e["rows"],
                       "reason": e["reason"], "source": e["source"]})
    return parsed


def load_each_row_counts(json_path=JSON_PATH):
    return parse_each_row_counts(_read(json_path))


def parse_stage_counts(entries):
    """The `stage_counts` entries (S4 task 5): a settled case's own count for each raw row it names at one stage.
    An entry holds `juris`, `stage`, `case_id`, `disposition`, `evidence`, `url` (may be empty) and `rows`, a non-empty
    list of sides (COUNT_SIDE_FIELDS) each with `counted` (0 = the row adds nothing at the stage) and, when counted,
    `year` (the year it counts in); a row counted 0 may name `counted_on`, the record of the same home that counts. Matching the rows to records is `match_stage_counts`'s work."""
    parsed = []
    for e in entries:
        if e["verdict"] != STAGE_COUNTS_VERDICT:
            continue
        where = e.get("case_id", "") or repr(e.get("juris"))
        for field in ("juris", "stage", "case_id", "disposition", "evidence", "rows"):
            if not e.get(field):
                raise ValueError("stage_counts entry lacks " + field + " in " + where)
        for side in e["rows"]:
            _check_count_side(side, where)
            n = side.get("counted")
            if not isinstance(n, int) or isinstance(n, bool) or n < 0:
                raise ValueError("stage_counts counted must be a count of 0 or more, got " + repr(n) + " in " + where)
            if n and not isinstance(side.get("year"), int):
                raise ValueError("stage_counts counted row lacks its year in " + where)
        for side in e["rows"]:
            if "published" in side and (not isinstance(side["published"], int) or side["published"] < 0
                                        or not side.get("counted")):
                raise ValueError("stage_counts published needs a counted row and a count of 0 or more in " + where)
        parsed.append({"juris": e["juris"], "stage": canonical_stage(e["stage"]), "case_id": e["case_id"],
                       "rows": list(e["rows"]), "source": e["case_id"]})
    return parsed


def load_stage_counts(json_path=JSON_PATH):
    return parse_stage_counts(_read(json_path))


def load(json_path=JSON_PATH):
    """The pair entries (`count_from` and `each_row_counts` entries are not pairs: see `load_count_from` and
    `load_each_row_counts`)."""
    entries = [e for e in _read(json_path) if e["verdict"] not in NON_PAIR_VERDICTS]
    kept, _ = collapse_entries(entries)
    return [
        {
            "identity": entry_identity(e),
            "verdict": e["verdict"],
            "reason": e["reason"],
            "source": e["source"],
            "raw": e,
        }
        for e in kept
    ]


def verdict_for(records, identity):
    """(verdict, evidence) for a pair, or None when no entry applies (the default rule)."""
    for rec in records:
        if rec["identity"] == identity:
            return (rec["verdict"], EVIDENCE)
    return None




# ---- Identity (P3-P4): do two housing records name one unit; the per-case decisions ---------------------
# Placed before the repair code, which reads its constants (`_MISSING_ID_TOKENS`) at import.
# The one definition site of identity: the missing-information predicates, the permit key, the parcel and
# address relations, the context builder, the pair verdict, the project-number census (J3), C6-25/C6-26,
# `build_row_identity` and the matchers of the per-case entries. The cases are
# `tests/fixtures/identity_cases.json`.

# ---------------------------------------------------------------------------
# Missing-information predicates
# ---------------------------------------------------------------------------

def _norm_str(val):
    if pd.isna(val):
        return ""
    s = str(val).strip()
    if not s or s.lower() in {"nan", "none"}:
        return ""
    return s.upper()


# Follows from the data: an APN or tracking id whose text is one of these tokens (any case) is
# missing information, not an identifier, the same as a blank one. The text stays in the output;
# every identity comparison goes through `_norm_id` / `_norm_key` and sees it as blank.
# Tokens are compared compact (upper-case letters and digits only), so N/A, N-A and n.a. are one.
_MISSING_ID_TOKENS = frozenset({"NA", "NONE", "NULL"})
_WEAK_ID_COLS = ("APN", "JURS_TRACKING_ID")


def _is_missing_token(text):
    """True when `text` is a missing-information token (N/A, NA, None, NULL, any case or punctuation)."""
    return re.sub(r"[^A-Z0-9]", "", str(text).upper()) in _MISSING_ID_TOKENS


def _norm_id(val):
    """`_norm_str` of an APN / tracking id, with a missing-information token as empty."""
    text = _norm_str(val)
    return "" if _is_missing_token(text) else text


def _norm_key(col, value):
    """`_norm_str`, except that a finite integral YEAR becomes its integer text ("2023.0" -> "2023")
    and an APN / tracking id token that means missing becomes empty (`_norm_id`)."""
    text = _norm_id(value) if col in _WEAK_ID_COLS else _norm_str(value)
    if col == "YEAR" and text:
        try:
            number = Decimal(text)
        except InvalidOperation:
            return text
        if _is_finite_integral(number):
            return str(int(number))
    return text


# Tracking-id placeholders (openspec identity item 1): the missing tokens plus the words and numbers
# jurisdictions type where no permit exists. The literal APN placeholder is a tenfold nine.
_TRACKING_PLACEHOLDERS = _MISSING_ID_TOKENS | {"SFR", "ADU", "99999", "0"}
_APN_PLACEHOLDERS = frozenset({"9999999999"})

# Exponent text and date formats are evidence of a damaged identifier.
_EXCEL_SCIENTIFIC = re.compile(r"\dE\+\d")
_EXCEL_MDY = re.compile(r"^\d{1,2}/\d{1,2}/\d{2,4}$")
_EXCEL_YMD = re.compile(r"^\d{4}-\d{1,2}-\d{1,2}$")
_EXCEL_DMON = re.compile(r"^\d{1,2}-(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)$")


def _text_stripped(value):
    """The cell as stripped text; a missing cell is the empty string."""
    return _text_raw(value).strip()


class _UnionFind:
    """Disjoint sets of hashable items; an item is its own set until joined. `find` halves the path."""

    def __init__(self):
        self.parent = {}

    def find(self, x):
        parent = self.parent
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(self, a, b):
        """Join a's set into b's: a's root points at b's root."""
        self.parent[self.find(a)] = self.find(b)


def _is_excel_date(text):
    return bool(_EXCEL_MDY.match(text) or _EXCEL_YMD.match(text) or _EXCEL_DMON.match(text))


# ---------------------------------------------------------------------------
# Permit key
# ---------------------------------------------------------------------------

# Ids split on `; / & : |`, newline and AND, and on a comma outside the thousands shape `29,064`.
_SPLIT_ID = re.compile(r"[;/&:|\n\r]|\bAND\b|(?<!\d),|,(?!\d{3}\b)")
# Convention 19: other whitespace (a newline still splits, item 2) splits an id field only between two id-like words (letters with 4 or
# more digits, or a hyphenated id), so lot ids such as `TR 28943 L15-` stay whole.
_ID_LIKE_WORD = re.compile(r"[A-Z]+\d{4,}[A-Z0-9]*|(?=[A-Z0-9-]*\d)[A-Z0-9]+(?:-[A-Z0-9]+)+")  # a hyphenated id holds a digit
# A designator standing alone with one short number (`Bldg 4`, `Lot 17`, `#4`) is not a permit number. The id
# `BLDG-20-02580` has two numbers, so it is not one. JUDGMENT, not ruled (the openspec says "short"): at most
# 3 digits. tablea2.csv holds 234 such ids of 1-3 digits and 37 of 4 or more (`BLDG-2202264`, `BLDG-24611`,
# `SP-1185`), which read as permit numbers (`t1/data_shapes.out`, `t1/data_shapes2.out`).
_DESIGNATOR_MAX_DIGITS = 3
_DESIGNATOR_ALONE = re.compile(r"^(?:LOT|UNIT|APT|SPACE|SPC|SP|STE|BLDG|#)\s*[-:.]?\s*\d{1,%d}$" % _DESIGNATOR_MAX_DIGITS)
# J3: a letters-only prefix (`BP `, `BCB`, `Permit No. `) is formatting.
# Letters-only words may be separated from the number by `#` (`Permit # B-24-22`, `ADU #20-0131`).
_LETTER_PREFIX = re.compile(r"^(?:[A-Z.#]+[\s\-_.]*)+(?=\d)")
# Item 2: a word of letters only (`ADU`, `Dr`, `Detached`) is dropped wherever it stands in the token.
_LETTERS_ONLY_WORD = re.compile(r"(?<![A-Z0-9])[A-Z]+(?![A-Z0-9])")
_NUMBER_RUN = re.compile(r"\d+")
_FLOOR_AREA = re.compile(r"(?<![A-Z0-9])\d[\d,.]*\s?(?:SQFT|SF|SQ\.?\s?FT)\b\.?")
_YEAR_THEN_RUN = re.compile(r"^(\d+)([^A-Z0-9]+)(\d+)")


_ALL_CODES = object()


def _split_tokens(text):
    for part in _SPLIT_ID.split(text):
        words = re.sub(r"[()]", " ", part).split()  # parentheses do not hide an id-like word
        if not words:
            yield part
            continue
        group = [words[0]]
        for word in words[1:]:
            if _ID_LIKE_WORD.fullmatch(group[-1]) and _ID_LIKE_WORD.fullmatch(word):
                yield " ".join(group)
                group = [word]
            else:
                group.append(word)
        yield " ".join(group)


def _inner_code(token, match):
    """C6-13: a letters-only word between hyphens after a digit (`PDS2020-RESPRI-000289`) is part of the number."""
    return (re.search(r"\d[\s\-.]+$", token[:match.start()]) is not None
            and re.match(r"[\s\-.]+\d", token[match.end():]) is not None)


def _key_prefix(key):
    """The letters-only prefix of a permit key (a two-form key from a stub has none)."""
    return key[2] if len(key) > 2 else ""


def _prefix_compatible(first, second):
    """J3 (Revision 116): a letters-only prefix difference is formatting only when one side has no prefix, one
    prefix contains the other (`BLDG` / `BLDGR`), or they differ by one letter (a substitution, an insertion, a
    deletion or a swap of two neighbours: `BFT` / `BF`, `SRP` / `SPR`). Entirely different prefixes are different
    series."""
    if not first or not second or first == second or first in second or second in first:
        return True
    if abs(len(first) - len(second)) > 1:
        return False
    if len(first) == len(second):
        diff = [i for i in range(len(first)) if first[i] != second[i]]
        return len(diff) == 1 or (len(diff) == 2 and diff[1] == diff[0] + 1
                                  and first[diff[0]] == second[diff[1]] and first[diff[1]] == second[diff[0]])
    short, long_ = sorted((first, second), key=len)
    return any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


# Cached: the forms read only the token, the codes (a frozenset, or the `_ALL_CODES` sentinel, which compares by
# identity) and import-time patterns, and the result is a tuple of text. Every pair check re-reads both permits.
@functools.lru_cache(maxsize=None)
def _token_forms(token, drop_codes=()):
    """(compact, numeric, prefix) of one permit token, or None when the token is not a permit number. `prefix` is
    its letters before the first digit; two tokens match only when a form is equal and the prefixes are compatible.
    Two tokens are equal when either form is equal: `compact` is the token without separators;
    `numeric` strips the leading zeros of every numeric run and writes a leading year run (2-digit 18-25
    or 4-digit 2018-2025, followed by a separator and a further run) as 4 digits."""
    token = token.strip()
    if not token or re.sub(r"[^A-Z0-9]", "", token) in _TRACKING_PLACEHOLDERS:
        return None
    if _DESIGNATOR_ALONE.match(token) or not re.search(r"\d", token):
        return None
    prefix = re.sub(r"[^A-Z]", "", re.match(r"[^0-9]*", token).group())
    token = _LETTERS_ONLY_WORD.sub(
        lambda m: m.group() if _inner_code(token, m) and not (drop_codes is _ALL_CODES or m.group() in drop_codes)
        else " ", token).lstrip(" -_.#")
    token = _LETTER_PREFIX.sub("", token)
    compact = re.sub(r"[^A-Z0-9]", "", token)
    lead = _YEAR_THEN_RUN.match(token)
    if lead and ((len(lead.group(1)) == 2 and 18 <= int(lead.group(1)) <= 25)
                 or (len(lead.group(1)) == 4 and 2018 <= int(lead.group(1)) <= 2025)):
        year = lead.group(1) if len(lead.group(1)) == 4 else "20" + lead.group(1)
        token = year + token[lead.end(1):]
    numeric = re.sub(r"[^A-Z0-9]", "", _NUMBER_RUN.sub(lambda m: m.group().lstrip("0") or "0", token))
    return compact, numeric, prefix


class _KeySet:
    """Permit keys matched by either form, in O(1). `drop_codes`: inner codes that are record-type labels."""
    __slots__ = ("compact", "numeric", "drop_codes")

    def __init__(self, keys=(), drop_codes=frozenset()):
        self.drop_codes = drop_codes
        keys = tuple(keys)
        self.compact, self.numeric = {}, {}
        for k in keys:
            self.compact.setdefault(k[0], set()).add(_key_prefix(k))
            self.numeric.setdefault(k[1], set()).add(_key_prefix(k))

    def has(self, key, prefix_rule="compatible"):
        """`key` is in the set. `prefix_rule` (J3): `any`, a letters-only prefix difference is formatting (one
        street address and one valid APN); `identical`, the prefixes must be equal (a different series);
        `compatible`, the context-free predicate `_prefix_compatible` (Revision 116)."""
        same = {"any": lambda first, second: True, "identical": lambda first, second: first == second,
                "compatible": _prefix_compatible}[prefix_rule]
        return (any(same(_key_prefix(key), p) for p in self.compact.get(key[0], ()))
                or any(same(_key_prefix(key), p) for p in self.numeric.get(key[1], ())))

    def __contains__(self, key):
        return self.has(key)


def permit_key(value, project_numbers=(), drop_codes=frozenset()):
    """The permit keys of a tracking id: a tuple of (compact, numeric) forms, one per token, in order and
    without repeats. A missing-information cell, a designator token and a token whose key is in
    `project_numbers` (an iterable of keys of this function) are left out; `()` is a missing permit."""
    text = _text_stripped(value).upper()
    if not text or _is_excel_date(text) or _EXCEL_SCIENTIFIC.search(text):
        return ()
    projects = project_numbers if isinstance(project_numbers, _KeySet) else _KeySet(project_numbers)
    codes = drop_codes if drop_codes is _ALL_CODES else frozenset(drop_codes) | projects.drop_codes
    keys = []
    for token in _split_tokens(text):
        forms = _token_forms(token, codes)
        # J3 (S4 task 3): a token is a project number only with the project number's own prefix
        if forms is not None and forms not in keys and not projects.has(forms, "identical"):
            keys.append(forms)
    return tuple(keys)


def permit_relation(keys_a, keys_b, prefix_rule="compatible", overlap_differs=True):
    """`equal` when a key of one side equals a key of the other (either form) and one side's keys are all on
    the other side (C6-25), `missing` when a side has none, else `differs`.

    `prefix_rule` (J3): `any` makes every letters-only prefix difference formatting and `identical` makes it a
    different permit; `relate` passes `any` only for two records at one street address with a house number and one
    valid APN. The default `compatible` is the context-free predicate `_prefix_compatible`. `overlap_differs` (C6-25): a shared id with an id on each side that the other lacks is
    two projects; `relate` passes True within one filing, and across filings only when both records hold one
    stage with different dates. The defaults are the context-free comparison."""
    if not keys_a or not keys_b:
        return "missing"
    other, own = _KeySet(keys_b), _KeySet(keys_a)
    if not any(other.has(key, prefix_rule) for key in keys_a):
        return "differs"
    # C6-25: a shared id with an id on each side that the other lacks is two projects under one permit
    # (`BIR24-003597; CDSU22-00024` against `BIR24-003597; CDSU24-00016`); a subset stays equal
    if (overlap_differs and any(not other.has(key, prefix_rule) for key in keys_a)
            and any(not own.has(key, prefix_rule) for key in keys_b)):
        return "differs"
    return "equal"


def _key_text(key):
    """A permit key as one string, its letters-only prefix and its compact form."""
    return _key_prefix(key) + key[0]


def _one_character_apart(first, second):
    """True when the two texts differ by exactly one inserted, deleted or substituted character."""
    if first == second or abs(len(first) - len(second)) > 1:
        return False
    if len(first) == len(second):
        return sum(x != y for x, y in zip(first, second)) == 1
    short, long_ = sorted((first, second), key=len)
    return any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


def _project_name_key(value, project_numbers, address=""):
    """C6-14: a word of a PROJECT_NAME holding both a letter and a digit (`B2207-232`, `(PEN19-0110)`) is a
    permit id, equality evidence only. A digits-only word (`1-4`) and plain words are not."""
    keys = []
    street = re.sub(r"\s+", "", _text_stripped(address).upper())
    # C6-14: digits followed by SF, SQFT or SQ FT are a floor area (`440SQFT`, `1728 SF`), not an id
    for word in _FLOOR_AREA.sub(" ", _text_stripped(value).upper()).split():
        word = word.strip("()[]{}<>,;.:\"'")
        # a word that is the start of the record's own street address (`1502BRAEBURN WAY`) is not an id
        # C6-14: letters and at least 3 digits; zoning codes (`R-2`, `MU-2`, `R-13`) are not ids
        if re.search(r"[A-Z]", word) and len(re.findall(r"\d", word)) >= 3 and not street.startswith(word):
            keys.extend(key for key in permit_key(word, project_numbers) if key not in keys)
    return tuple(keys)


# ---------------------------------------------------------------------------
# Parcel relation
# ---------------------------------------------------------------------------

# P6 (Diego, 2026-11-27): designator words and prose in the APN field are damage.
# Prefixes and suffixes on parcel numbers are valid, and validity has no length cutoff.
_APN_DESIGNATOR_WORD = re.compile(r"\b(?:TBDLOT|LOT|TBD|BLDG|APT|UNIT|STE|SP|SPACE)(?=\b|\d)")
_APN_LETTER_WORD = re.compile(r"[A-Z]{3,}")


def _apn_digits(text):
    return re.sub(r"\D", "", text).lstrip("0")


def apn_has_exponent_text(apn):
    """Recognize the exponent text the export sometimes holds in a parcel field."""
    return _EXCEL_SCIENTIFIC.search(_text_stripped(apn).upper()) is not None


def parcel_state(apn):
    """Read the entered APN as usable, missing (digitless, all-zero or placeholder), or damaged."""
    text = _text_stripped(apn).upper()
    if text in _APN_PLACEHOLDERS or not re.sub(r"\D", "", text).strip("0"):
        return "missing"
    if (apn_has_exponent_text(text) or _is_excel_date(text) or "/" in text
            or _APN_DESIGNATOR_WORD.search(text) or (_APN_LETTER_WORD.search(text) and re.search(r"\s", text))):
        return "unknown"
    return "ok"


def _same_parcel(left, right):
    """Equal digits, or one is the other with a `000` or `0000` suffix (`030610113` = `306101130000`)."""
    return (left == right or any(left == right + z or right == left + z for z in ("000", "0000")))


def parcel_relation(a_apn, a_prior, b_apn, b_prior):
    """`equal` / `differs` over the usable APNs (the APN and the prior APN of each side; digits only,
    leading zeros ignored, a `000` suffix tolerated); `missing` when neither side has a usable or damaged
    APN; else `unknown`. Equal parcels alone never link two records (see `relate`)."""
    usable, states = [], []
    for apn, prior in ((a_apn, a_prior), (b_apn, b_prior)):
        parts = [(v, parcel_state(v)) for v in (apn, prior)]
        usable.append([_apn_digits(_text_stripped(v).upper()) for v, s in parts if s == "ok"])
        states.append({s for _, s in parts})
    if usable[0] and usable[1]:
        if any(_same_parcel(x, y) for x in usable[0] for y in usable[1]):
            return "equal"
        # item 4(B): a damaged APN on either side leaves the parcels unknown, whatever the prior APNs say
        return "unknown" if "unknown" in (parcel_state(a_apn), parcel_state(b_apn)) else "differs"
    return "missing" if all("unknown" not in s and "ok" not in s for s in states) else "unknown"


# ---------------------------------------------------------------------------
# Address relation
# ---------------------------------------------------------------------------

_COMPASS = {"N": "N", "NORTH": "N", "S": "S", "SOUTH": "S", "E": "E", "EAST": "E", "W": "W", "WEST": "W",
            "NE": "NE", "NORTHEAST": "NE", "NW": "NW", "NORTHWEST": "NW",
            "SE": "SE", "SOUTHEAST": "SE", "SW": "SW", "SOUTHWEST": "SW"}
# USPS Publication 28 street suffixes (the common ones), each to its standard abbreviation.
_SUFFIX = {}
for _canonical, _words in (
        ("ST", ("ST", "STREET", "STR")), ("AVE", ("AVE", "AV", "AVENUE")), ("RD", ("RD", "ROAD")),
        ("DR", ("DR", "DRIVE")), ("LN", ("LN", "LANE")), ("CT", ("CT", "COURT")), ("PL", ("PL", "PLACE")),
        ("BLVD", ("BLVD", "BOULEVARD")), ("CIR", ("CIR", "CIRCLE", "CICLE")), ("TER", ("TER", "TERRACE")),
        ("TRL", ("TRL", "TRAIL")), ("WAY", ("WAY", "WY")), ("LOOP", ("LOOP",)), ("PKWY", ("PKWY", "PARKWAY")),
        ("HWY", ("HWY", "HIGHWAY")), ("SQ", ("SQ", "SQUARE")), ("ALY", ("ALY", "ALLEY")),
        ("PLZ", ("PLZ", "PLAZA")), ("CV", ("CV", "COVE")), ("XNG", ("XNG", "XING", "CROSSING")),
        ("EXT", ("EXT", "EXTENSION")), ("FWY", ("FWY", "FREEWAY")), ("EXPY", ("EXPY", "EXPRESSWAY")),
        ("CYN", ("CYN", "CANYON")), ("PATH", ("PATH",)), ("ROW", ("ROW",)), ("RUN", ("RUN",)), ("WALK", ("WALK",))):
    for _word in _words:
        _SUFFIX[_word] = _canonical
# Convention 16: the one explicit misspelling read as its suffix; a pair that differs by it logs `address_suffix_entry`.
_MISSPELLED_SUFFIX = re.compile(r"\bCICLE\b")
# A house number of at least this many nines is a placeholder (`999999 SEE DESCRIPTION`). JUDGMENT, not ruled:
# tablea2.csv holds 149 `999999 SEE DESCRIPTION`, 158 `999999` in all, 18 `9999` (9 of them `TO BE
# ASSIGNED`), 1 `99999` and 67 `999` (`t1/data_shapes2.out`).
_PLACEHOLDER_NINES = 5
# P5 (Diego, 2026-11-27): these phrases declare the street missing regardless of any leading number.
_PLACEHOLDER_ADDRESS_PHRASE = re.compile(
    r"\b(?:TO\s+BE\s+ASSIGNED|TBD|NOT\s+ASSIGNED|NO\s+ASSIGNED|NO\s+ADDRESS|UNKNOWN|NONE\s+ASSIGNED)\b"
)
# Designator words; the value that follows is compared, not the word (`#A` equals `UNIT A`).
_DESIGNATORS = frozenset({"UNIT", "APT", "APARTMENT", "STE", "SUITE", "SPACE", "SPC", "SP", "LOT", "BLDG",
                          "BUILDING", "VILLA", "TRLR", "TRAILER", "#"})
_DESIGNATOR_PATTERN = "|".join(sorted(map(re.escape, _DESIGNATORS - {"#"})))
# P4 (Diego, 2026-11-27): a whole cell containing only a short designator has no street.
_DESIGNATOR_ADDRESS_ALONE = re.compile(
    r"(?:\s*(?:#|" + _DESIGNATOR_PATTERN + r"))+"
    r"\s*(?:[-:.]\s*)?\d{1,%d}" % _DESIGNATOR_MAX_DIGITS
)

# P1 (Diego, 2026-11-27): a no-digit location with a connector and at least two suffix words is an address.
_INTERSECTION_CONNECTOR = re.compile(r"\b(?:AND|AT)\b|[&@/]")
_INTERSECTION_WORD = re.compile(r"[A-Z]+")
_CORNER_QUALIFIER = re.compile(
    r"^(?:(?:SEC|NEC|NWC|SWC)(?: OF)?|"
    r"(?:(?:(?:N(?:ORTH)?|S(?:OUTH)?)[ /-]?(?:EAST|WEST)|[NS][ /-][EW]|NE|NW|SE|SW) )?CORNER(?: OF)?|"
    r"(?:(?:NE|NW|SE|SW) )?INTERSECTION OF) "
)
# Revision 39: keep positional language, unit letters, locality tails and multi-street descriptions in the key.
_LOCATION_TAIL = re.compile(r"[,#]|\b(?:IN THE|" + _DESIGNATOR_PATTERN + r")\b")
_RELATIVE_LOCATION = re.compile(r"\b(?:BETWEEN|OF|OFF|NEAR|ALONG|MILE)\b")
_DESCRIPTION_CONNECTOR = re.compile("(" + _INTERSECTION_CONNECTOR.pattern + ")")
# P3 uses at least three adjoining letters. Ordinals such as 5TH remain street names.
_GLUED_HOUSE_NUMBER = re.compile(r"^(\d+)(?=[A-Z]{3})")
_HOUSE_NUMBER_PREFIX = re.compile(r"^[^A-Z0-9]+(?=\d)")  # any leading punctuation before the house number
# Convention 9: a fraction after the number (`5418 1/2`) belongs to the house number.
_HOUSE_NUMBER = r"\d+(?: \d/\d)?[A-Z]?"
_HOUSE_NUMBER_RUN = re.compile(_HOUSE_NUMBER)
# Convention 18: a city, state or zip tail after a trailing unit number.
_LOCALITY_TAIL = re.compile(r"(?:[A-Z]+ )*(?:[A-Z]{2}|\d{5}(?:-\d{4})?|[A-Z]{2} \d{5}(?:-\d{4})?)")
_COORDINATE_PAIR = re.compile(r"-?\d{1,2}\.\d{3,}\s*,\s*-?\d{2,3}\.\d{3,}")
# Convention 25 (C7 settlement, 2026-11-30), address cleanup shapes.
_GLUED_HALF = re.compile(r"^(\s*\d{2,})1/2(?=[A-Za-z])(.*)$", re.S)   # (g) `8221/2STolandSt`
_CAMEL_BREAK = re.compile(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_STATE_ZIP_TAIL = re.compile(r"(?:[A-Z]{2})?\s*(?:\d{5}(?:-\d{4})?)?")        # (a) the last comma segment `CA`, `CA 95648`, `95648`
_AMPERSAND_LETTER = re.compile(r"\b([A-Z]+)\s*&\s*([A-Z])(?=\s*(?:,|$))")  # (h) `ST & A`
_ALT = lambda words: "|".join(sorted(map(re.escape, words), key=len, reverse=True))
_DIRECTION_COMMA = re.compile(r"^(\d+[A-Z]?)\s+(" + _ALT(_COMPASS) + r")\s*,\s*(?=[A-Z]{2})")  # (f) `14282 W, Monterey`
# (c) `1) address - 1001 sumner ave` keeps 1001; `[ADU: 123 Main St]` keeps 123
_LEADING_LABEL = re.compile(r"^\s*(?:\d{1,2}\)\s*(?:[A-Z ]+[-:]\s*)?|\[[A-Z ]+:\s*)(?=\d)")
_SUFFIX_COMMA_LETTER = re.compile(r"^(\d+[A-Z]?)\s+(" + _ALT(_SUFFIX) + r")\s*,\s*([A-Z])(?=\s*(?:,|$))")  # (i) `34633 Ave, H`


@dataclass(frozen=True)
class _Address:
    numbers: frozenset | None   # house numbers (a range `12-16` is its two ends); None when there is none
    predir: str
    name: tuple
    suffix: str
    postdir: str
    designators: tuple
    text: str                   # the whole normalized text, compared when there is no house number
    intersection: tuple | None = None  # order-independent pair of normalized streets for a plain crossing
    fused_street: bool = False         # one unseparated street token after a glued house number
    number_interval: tuple[int, int] | None = None  # continuous hyphen range for P7
    link_numbers: frozenset | None = None  # every house number of a `;` address list, for R7 membership
    designator_kinds: tuple = ()  # parallel to `designators`: the kind word (`UNIT`, `BLDG`, ...) or `#`
    leftover: bool = False  # words after the suffix that no rule read (a misspelled suffix, a stray word)
    dirs: frozenset = frozenset()  # every directional of the street, before or after the name
    locality_tail: bool = False  # comma form ending in a state or zip segment, no suffix word: the name may end in the city (25a)
    listing: str | None = None  # convention 21: a `;` list whose first address is incomplete, compared as written

    @property
    def direction(self):
        """The street's directionals wherever they stand (before or after the name), as one text, or ''."""
        return ",".join(sorted(self.dirs))

    def matches_fused_street(self, other):
        """Compare a fused spelling to the other address's street roles."""
        if not self.fused_street:
            return False
        fused = "".join((self.predir, *self.name, self.postdir))
        name = "".join((other.predir, *other.name))
        if not fused.startswith(name):
            return False
        ending = fused[len(name):]
        if not ending.endswith(other.postdir):
            return False
        suffix = ending.removesuffix(other.postdir)
        return _SUFFIX.get(suffix, suffix) == other.suffix


_KIND = {"UNIT": "UNIT", "APT": "APT", "APARTMENT": "APT", "STE": "STE", "SUITE": "STE", "SPACE": "SPACE",
         "SPC": "SPACE", "SP": "SPACE", "LOT": "LOT", "BLDG": "BLDG", "BUILDING": "BLDG", "VILLA": "VILLA",
         "TRLR": "TRLR", "TRAILER": "TRLR"}


def _pull_designators(tokens, kinds=None):
    """(designator values, the other tokens). A run of designator words (`Unit: UNIT A`) takes the one value
    after it. `kinds`, when given, receives the kind of each: the last designator word of the run that is not the
    `#` sign, or `#` (which equals any kind: `Unit #B` = `#B`, `BLDG D` = `#D`)."""
    tokens = [t.lstrip("-") for t in tokens if t.lstrip("-")]  # `-BUILDING 7` is `BUILDING 7`
    values, rest, i = [], [], 0
    while i < len(tokens):
        if tokens[i] in _DESIGNATORS:
            j = i + 1
            while j < len(tokens) and tokens[j] in _DESIGNATORS:
                j += 1
            if j < len(tokens):
                values.append(tokens[j])
                if kinds is not None:
                    named = [t for t in tokens[i:j] if t != "#"]
                    kinds.append(_KIND.get(named[-1], "#") if named else "#")
            i = j + 1
        else:
            rest.append(tokens[i])
            i += 1
    return values, rest


def _intersection_street(words):
    """Normalize the suffix and directional roles without changing a street's name."""
    if len(words) >= 3 and words[0] in _COMPASS:
        words[0] = _COMPASS[words[0]]
    if words[-1] in _SUFFIX:
        words[-1] = _SUFFIX[words[-1]]
    elif len(words) >= 3 and words[-2] in _SUFFIX and words[-1] in _COMPASS:
        words[-2] = _SUFFIX[words[-2]]
        words[-1] = _COMPASS[words[-1]]
    elif words[0] in _SUFFIX:  # "Avenue D"
        words[0] = _SUFFIX[words[0]]
    return tuple(words)


def _normalize_location_text(text):
    """Normalize street parts while retaining description order and the entered locality or unit."""
    tail = _LOCATION_TAIL.search(text)
    street_text = text[:tail.start()] if tail else text
    parts = _DESCRIPTION_CONNECTOR.split(street_text)
    for i in range(0, len(parts), 2):
        words = parts[i].split()
        parts[i] = " ".join(_intersection_street(words) if len(words) >= 2 else words)
    if tail:
        parts.append(text[tail.start():])
    return " ".join(part for part in parts if part)


def _intersection_streets(text):
    """Sort the normalized parts of a plain crossing. Descriptions keep their full text."""
    text = _CORNER_QUALIFIER.sub("", text)
    if _LOCATION_TAIL.search(text) or _RELATIVE_LOCATION.search(text):
        return None
    street_parts = [part.split() for part in _INTERSECTION_CONNECTOR.split(text)]
    if len(street_parts) != 2 or not all(
            len(words) >= 2 and any(word in _SUFFIX for word in words) for words in street_parts):
        return None
    # "Oak St Pine Ave and Elm Rd" holds more than two street names.
    if any(words[-1] in _SUFFIX and any(word in _SUFFIX for word in words[1:-2]) for words in street_parts):
        return None
    return tuple(sorted(_intersection_street(words) for words in street_parts))


def _locality_follows_direction(text):
    """25(f): in `1715 S ,SACRAMENTO,CA` the segment after the comma is the city (no suffix word, a state or zip
    after it), so the lone letter before the comma is the street name, not a directional."""
    match = _DIRECTION_COMMA.match(text)
    if match is None:
        return False
    segments = [t.strip() for t in text[match.end():].split(",")]
    return (len(segments) >= 2 and not any(w in _SUFFIX for w in re.findall(r"[A-Z0-9]+", segments[0]))
            and _STATE_ZIP_TAIL.fullmatch(segments[-1]) is not None and bool(segments[-1]))


def _first_address_complete(part):
    """Convention 21: a house number, a street name and a suffix word."""
    words = re.findall(r"[A-Z0-9]+", part.upper())
    rest = words[1:]
    return (bool(words) and re.fullmatch(r"\d+[A-Z]?", words[0]) is not None
            and any(w in _SUFFIX for w in rest)
            and any(not w.isdigit() and w not in _SUFFIX and w not in _COMPASS for w in rest))


def _parse_address(raw, unit_letters=False):
    """Read a street address or a qualifying no-digit location. Missing information returns None."""
    return _parse_address_text(_text_stripped(raw), unit_letters)


# Cached: the parse reads only the text and import-time constants, and `_Address` is frozen. A run parses the
# same addresses millions of times (pair checks re-read both records).
@functools.lru_cache(maxsize=None)
def _parse_address_text(entered, unit_letters):
    """`_parse_address` of text already stripped."""
    half = _GLUED_HALF.match(entered)
    if half:  # (g) an Excel-glued `NNN1/2` reads `NNN 1/2`, and the camel-case words after it are split
        entered = f"{half.group(1)} 1/2 " + _CAMEL_BREAK.sub(" ", half.group(2))
    text = entered.upper()
    if _PLACEHOLDER_ADDRESS_PHRASE.search(text) or _COORDINATE_PAIR.fullmatch(text):
        return None
    if not re.search(r"\d", text):
        if (not _INTERSECTION_CONNECTOR.search(text)
                or sum(word in _SUFFIX for word in _INTERSECTION_WORD.findall(text)) < 2):
            return None
        text = " ".join(text.replace(".", "").replace("'", "").split())
        intersection = _intersection_streets(text)
        if intersection is None:
            text = _normalize_location_text(text)
        return _Address(None, "", (), "", "", (), text, intersection)
    if _DESIGNATOR_ADDRESS_ALONE.fullmatch(text):
        return None
    text = _LEADING_LABEL.sub("", text)  # (c) a numbered or bracketed label keeps the address that follows
    prefix = _HOUSE_NUMBER_PREFIX.match(text)
    if prefix:
        if text.startswith("("):
            text = text.removesuffix(")")
        text = text[prefix.end():]
    if not _locality_follows_direction(text):
        text = _DIRECTION_COMMA.sub(r"\1 \2 ", text)  # (f)
    text = _SUFFIX_COMMA_LETTER.sub(r"\1 \2 \3", text)  # (i)
    list_numbers = None
    listing = None
    if ";" in text:
        found = []
        for part in text.split(";"):
            lead_part = re.match(r"[(#\-]?\s*(" + _HOUSE_NUMBER + r"(?:\s*[-/&]\s*" + _HOUSE_NUMBER + r")*)", part.strip())
            if lead_part:
                found += _HOUSE_NUMBER_RUN.findall(re.sub(r"\s*([-/&])\s*", r"\1", lead_part.group(1)))
        list_numbers = frozenset(n.lstrip("0") or "0" for n in found) or None
        parts = [part.strip() for part in text.split(";")]
        if _first_address_complete(parts[0]):
            # convention 21: the list reads as its first address, and a `; #99` tail is a unit designator
            units = [part for part in parts[1:] if re.fullmatch(r"#\s*[A-Z]?\d+[A-Z]?|#\s*[A-Z]", part)]
            text = ", ".join([parts[0], *units])
        else:
            listing = " ".join(text.split())  # an incomplete first address: the list is compared as written
            text = parts[0]
    glued_number = _GLUED_HOUSE_NUMBER.match(text)
    # Convention 15: a parenthesized designator (`(LOT 11)`) is a designator; other parentheses are dropped.
    text = re.sub(r"\(\s*((?:#|" + _DESIGNATOR_PATTERN + r")\s*[-:.#]?\s*[A-Z]?\d[^)]*)\)", r" \1 ", text)
    text = re.sub(r"\([^)]*\)", " ", text)
    text = re.sub(r"[\[\]()]", "", text)  # (c) stray brackets and parentheses drop as periods do
    text = _AMPERSAND_LETTER.sub(lambda m: f"{m.group(1)} # {m.group(2)}" if m.group(1) in _SUFFIX else m.group(0), text)  # (h)
    text = re.sub(r"\s*&\s*", "&", text)  # convention 14: spacing around `&` is normalized
    text = text.replace("#", " # ").replace(".", "").replace("'", "").replace(":", " ")
    segments = [re.sub(r"\s+", " ", s).strip() for s in re.split(r"[,;\n\r]+", text)]  # `;` lists read by the first address
    segments = [s for s in segments if s]
    if not segments:
        return None
    listed = []
    while len(segments) > 1 and re.fullmatch(r"(?:&|AND\s)?\s*\d+[A-Z]?", segments[0]):
        listed.append(re.sub(r"\D", "", segments.pop(0)))
    first = re.sub(r"^(?:&|AND\s)\s*", "", segments[0])
    if glued_number:
        first = _GLUED_HOUSE_NUMBER.sub(r"\1 ", first)
    first = re.sub(r"^(\d+[A-Z]?)\s+AND\s+(?=\d)", r"\1&", first)  # `7390 and 7392 Solstice Place`: a number list
    first = re.sub(r"(?<=\d)\s*([-/&])\s*(?=\d)", r"\1", first)
    first = re.sub(r"^(\d+) (\d/\d)-(\d/\d)\b", r"\1 \2-\1 \3", first)  # `315 1/2-1/4`: 315 1/2 to 315 1/4
    first = re.sub(r"^(\d+)\s*-\s*([A-Z])\b", r"\1 # \2", first)
    lead = re.match(r"(" + _HOUSE_NUMBER + r"(?:[-/&]" + _HOUSE_NUMBER + r")*)\b\s*(.*)", first)
    numbers = None
    interval = None
    if lead:
        house = lead.group(1)
        numbers = frozenset(n.lstrip("0") or "0" for n in [*listed, *_HOUSE_NUMBER_RUN.findall(house)])
        if any(re.fullmatch(r"9{%d,}" % _PLACEHOLDER_NINES, n) or n == "0" for n in numbers):
            return None  # placeholder nines (convention 5) and an all-zero house number (convention 17)
        if re.fullmatch(r"\d+-\d+", house):
            first_number, last_number = map(int, house.split("-"))
            interval = min(first_number, last_number), max(first_number, last_number)
        first = lead.group(2)
    kinds, lead_letters = [], []
    # (b) a single letter right after the house number, glued or spaced, is the unit letter (`150 B Well Water Ln`
    # = `150B Well Water Ln`); N, S, E and W stay directionals, and a letter that is the whole street (`100 A ST`) stays a street
    glued_letter = re.fullmatch(r"(\d+)([A-Z])", lead.group(1)) if lead else None
    if glued_letter and glued_letter.group(2) not in _COMPASS and not interval:
        numbers = frozenset(n.lstrip("0") or "0" for n in [*listed, glued_letter.group(1)])
        lead_letters.append(glued_letter.group(2))
    elif lead and (spaced := first.split()) and re.fullmatch(r"[A-Z]", spaced[0]) and spaced[0] not in _COMPASS and any(
            t not in _SUFFIX and t not in _COMPASS and t not in _DESIGNATORS for t in spaced[1:]):
        lead_letters.append(spaced[0])
        first = " ".join(spaced[1:])
    kinds += ["#"] * len(lead_letters)
    designators, tokens = _pull_designators(first.split(), kinds)
    designators = lead_letters + designators
    postdir = ""
    for segment in segments[1:]:
        values, rest = _pull_designators(segment.split(), kinds)
        designators += values
        if len(rest) == 1 and re.fullmatch(r"[A-Z]", rest[0]):
            if rest[0] in _COMPASS:
                postdir = postdir or _COMPASS[rest[0]]
            else:
                designators.append(rest[0])
                kinds.append("#")
        elif len(rest) == 1 and re.fullmatch(r"\d{1,%d}" % _DESIGNATOR_MAX_DIGITS, rest[0]):
            designators.append(rest[0])  # convention 18: a bare 1-3 digit comma segment is a unit
            kinds.append("#")
    predirs = []
    # directionals before the name: a street named by a direction (`NORTH ST`, `N ST`, `2 North`) keeps it as its
    # name; `W NORTH ST` has directional W; `N EAST RUSTIC ROAD` has directionals N and E (name RUSTIC)
    def _name_follows(rest):
        """A name word (not a direction) stands before the first suffix word of `rest`."""
        stop = next((i for i, t in enumerate(rest) if t in _SUFFIX), len(rest))
        return any(t not in _COMPASS for t in rest[:stop])

    while len(tokens) >= 2 and tokens[0] in _COMPASS and _name_follows(tokens[1:]):
        predirs.append(_COMPASS[tokens[0]])
        tokens = tokens[1:]
    if not predirs and len(tokens) >= 2 and tokens[0] in _COMPASS and not (len(tokens) == 2 and tokens[1] in _SUFFIX):
        predirs.append(_COMPASS[tokens[0]])
        tokens = tokens[1:]
    predir = "".join(predirs)
    # Convention 16: a doubled suffix word reads once; the last suffix word is the suffix, earlier suffix-like
    # words are part of the name.
    collapsed = []
    for token in tokens:
        if not (collapsed and token in _SUFFIX and _SUFFIX.get(collapsed[-1]) == _SUFFIX[token]):
            collapsed.append(token)
    tokens = collapsed
    cut = next((i for i in range(len(tokens) - 1, 0, -1) if tokens[i] in _SUFFIX), None)
    if cut is None and tokens and tokens[0] in _SUFFIX:
        tokens = [_SUFFIX[tokens[0]], *tokens[1:]]  # `Avenue K-10`: the leading suffix word in its standard form
    suffix, after, used_after = "", [], False
    if cut is not None:
        suffix, after = _SUFFIX[tokens[cut]], tokens[cut + 1:]
        tokens = tokens[:cut]
    if (cut is None and len(tokens) >= 3 and tokens[-1] in _COMPASS and not (unit_letters and len(tokens[-1]) == 1)
            and any(t not in _COMPASS for t in tokens[1:-1])):
        # convention 13: the directional after a suffixless street (`223 Rock River N` = `223 N Rock River`)
        after = [tokens[-1]]
        tokens = tokens[:-1]
    if after and after[0] in _COMPASS and not (unit_letters and len(after) == 1 and len(after[0]) == 1):
        postdir, after = _COMPASS[after[0]], after[1:]  # convention 20: a lone letter may be a unit instead
    if after and re.fullmatch(r"[A-Z](?:&[A-Z])*", after[0]):
        designators.append(after[0])
        kinds.append("#")
        used_after = True
    elif (suffix and numbers and after and len(after) == 1 and re.fullmatch(r"\d+[A-Z]", after[0])
            and after[0][:-1].lstrip("0") in numbers):
        designators.append(after[0][-1])  # `5800 TEHAMA AVE 5800A`: the house number with a unit letter
        kinds.append("#")
        used_after = True
    elif (suffix and after and re.fullmatch(r"\d{1,%d}" % _DESIGNATOR_MAX_DIGITS, after[0])
            and (len(after) == 1 or _LOCALITY_TAIL.fullmatch(" ".join(after[1:])))):
        designators.append(after[0])  # conventions 10 and 18: a short bare number after a complete street
        kinds.append("#")
        used_after = True
    # Convention 12: a number with no street, or a place name with no street (`135`, `NORTH RICHMOND`), is a
    # missing address (no digit at all is missing under item 1, in the branch above). A street with a digit but no house number (`5th Street`, `NEEDHAM AVE LOT 7`, a relative-position
    # description) is compared on its normalized text (items 4 and 7; P1 ruling 2026-11-28).
    if numbers is None and _INTERSECTION_CONNECTOR.search(" ".join(segments)):
        # Convention 1 with a numbered street (`Lincoln Street & 3rd Avenue`): a connector between two street names
        # with at least two suffix words is an address (P1); with fewer it is missing
        entered = " ".join(segments)
        if sum(w in _SUFFIX for w in re.findall(r"[A-Z0-9]+", entered)) < 2:
            return None
        crossing = " ".join(entered.replace("&", " & ").split())
        intersection = _intersection_streets(crossing)
        if intersection is None:
            crossing = _normalize_location_text(crossing)
        return _Address(None, "", (), "", "", (), crossing, intersection)
    if numbers is None:
        # Convention 12: a street with only a city, state or zip tail (`MISSION ST, HESPERIA, CA 92345`) has no digit
        # once the tail is stripped, so it is missing under identity item 1
        if not re.search(r"\d", re.sub(r"[,\s]+(?:[A-Z]{2}\s+)?\d{5}(?:-\d{4})?$", "", " ".join(segments))):
            return None
        if not any(w in _SUFFIX for w in re.findall(r"[A-Z0-9]+", " ".join(segments))):
            return None
        segments[0] = _normalize_location_text(segments[0])
    elif not tokens:
        return None
    return _Address(numbers, predir, tuple(tokens), suffix, postdir, tuple(designators), " ".join(segments),
                    fused_street=bool(glued_number and len(tokens) == 1 and not suffix), number_interval=interval,
                    link_numbers=list_numbers, designator_kinds=tuple(kinds) if len(kinds) == len(designators) else (),
                    leftover=len(after) > (1 if used_after else 0),
                    dirs=frozenset(predirs) | ({postdir} if postdir else frozenset()),
                    locality_tail=cut is None and len(segments) >= 2 and bool(_STATE_ZIP_TAIL.fullmatch(segments[-1])),
                    listing=listing)


def address_relation(a, b):
    """`m` (a side is blank or has a placeholder number), `ne` (different street address), `eq`, `pre` (same
    number and street, the suffix missing on one side), `umiss` (a unit designator on one side only) or
    `unit_ne` (different designators). Handles USPS suffixes, compass words, city, state and zip tails,
    two-street crossings, and designators (`UNIT n`, `#x`, `LOT`, `BLDG`, `APT`, `STE`, `SP/SPC/SPACE`, `VILLA`, a doubled
    designator word, a bare unit letter) and house-number ranges (`12-16`, `12&14`, `12/14`: equal when
    the ends are equal)."""
    return _compare_addresses(_parse_address(a), _parse_address(b))


def _full_words(address):
    """The street's words with every suffix-like word in its standard form (`CANYON` is `CYN`)."""
    return tuple(_SUFFIX.get(w, w) for w in address.name) + ((address.suffix,) if address.suffix else ())


def _without_trailing_suffix(address):
    words = _full_words(address)
    return words[:-1] if address.suffix else None


def _trim_locality(left, right):
    """Convention 25(a): a comma-form address with a state or zip tail and no suffix word may end its name in the
    city (the other side may carry a suffix word) (`1940 BEALE CI LINCOLN, CA 95648`); when the other side's name is the front of it, the city is the tail."""
    for longer, shorter in ((left, right), (right, left)):
        if (longer.locality_tail and not longer.suffix and len(longer.name) > len(shorter.name)
                and longer.name[:len(shorter.name)] == shorter.name):
            trimmed = replace(longer, name=shorter.name, locality_tail=False)
            return (trimmed, right) if longer is left else (left, trimmed)
    return left, right


def _designator_values(address):
    """Convention 25(e): punctuation inside a designator drops (`LOT E-11` = `LOT E11`)."""
    return tuple(re.sub(r"[^A-Z0-9]", "", d) or d for d in address.designators)


def _joined(words):
    """Convention 25(d): street names compare with internal spaces removed."""
    return "".join(words)


def _designators_unrelated(left, right):
    """C6-19: two different designator sets are `unit_ne` unless either has a numeric range (`\\d-\\d`) or a
    designator equals one on the other side with a house number in front (`A` and `206A` at 206)."""
    values = [*left.designators, *right.designators]
    if any(re.search(r"\d\s*-\s*\d", d) for d in values):
        return False
    for mine, theirs in ((left, right), (right, left)):
        numbers = {n for n in mine.numbers if n.isdigit()}
        if any(n + d == t for d in mine.designators for t in theirs.designators for n in numbers):
            return False
    return True


def _compare_addresses(left, right):
    if left is None or right is None:
        return "m"
    if left.intersection is not None or right.intersection is not None:
        return "eq" if left.intersection == right.intersection else "ne"
    if left.numbers is None or right.numbers is None:
        return "eq" if left.numbers is right.numbers is None and left.text == right.text else "ne"
    if left.numbers != right.numbers:
        return "ne"
    if left.listing or right.listing:
        return "eq" if left.listing == right.listing else "ne"  # convention 21: an incomplete list as written
    left, right = _trim_locality(left, right)
    # Convention 13: a directional is part of the street name, equal before or after it; different
    # directionals are different streets; a directional on one side only reads `pre`.
    left_direction, right_direction = left.direction, right.direction
    same_street = (
        _joined(left.name) == _joined(right.name)
        and (not (left_direction and right_direction) or left_direction == right_direction)
        and (not (left.suffix and right.suffix) or left.suffix == right.suffix)
    )
    # Convention 16 (refined): one street's words equal the other's minus a trailing suffix word (`Old Topanga Canyon`
    # and `Old Topanga Canyon Rd`; `620 SILVER SPUR` and `620 SILVER SPUR WAY`): the suffix is missing on one side
    trailing_suffix = (not same_street and not left.leftover and not right.leftover and (not (left_direction and right_direction) or left_direction == right_direction)
                       and (_joined(_without_trailing_suffix(right) or ()) == _joined(_full_words(left)) and _without_trailing_suffix(right) is not None
                            or _joined(_without_trailing_suffix(left) or ()) == _joined(_full_words(right)) and _without_trailing_suffix(left) is not None))
    if (not same_street and not trailing_suffix
            and not (left.matches_fused_street(right) or right.matches_fused_street(left))):
        return "ne"
    left_designators, right_designators = _designator_values(left), _designator_values(right)
    if left_designators != right_designators:
        if not left.designators or not right.designators:
            return "umiss"
        if not _designators_unrelated(left, right):
            # C6-19: a range, or a designator that is the other with the house number in front, reads as if
            # neither record carried a designator
            return "pre" if (same_street or trailing_suffix) and (bool(left.suffix) != bool(right.suffix)
                                                                  or bool(left_direction) != bool(right_direction)
                                                                  or trailing_suffix) else "eq"
        return "unit_ne"
    if left.designator_kinds and right.designator_kinds and any(
            x[1] != y[1] and "#" not in (x[1], y[1])
            for x, y in zip(sorted(zip(left_designators, left.designator_kinds)),
                            sorted(zip(right_designators, right.designator_kinds)))):
        return "unit_ne"  # the same identifier on different kinds of unit (`BLDG D` and `UNIT D`)
    tail_missing = bool(left.suffix) != bool(right.suffix) or bool(left_direction) != bool(right_direction)
    return "pre" if (same_street or trailing_suffix) and (tail_missing or trailing_suffix) else "eq"


# C6-12: a NOTES cell that is only a unit or building designator (`B101`, `Unit A`, `Unit 215`, `#5`, `BLDG 8`;
# `Unit N of M` reads as `Unit N`).
_NOTES_DESIGNATOR = re.compile(
    r"(?:(?:" + _DESIGNATOR_PATTERN + r"|#)\s*[-:.#]?\s*(\d{1,4}[A-Z]?|[A-Z]\d{0,4})"
    r"|([A-Z]\d{1,3}))(?:\s+OF\s+\d+)?")


def _notes_designator(notes):
    match = _NOTES_DESIGNATOR.fullmatch(_text_stripped(notes).upper().rstrip(".").strip())
    return (match.group(1) or match.group(2)) if match else None


def _effective_addresses(left, right, notes_a, notes_b):
    """The parsed addresses of two records with C6-12 applied: a record whose NOTES is a designator and whose
    address carries none takes it as its address designator, when the other record carries a designator.
    `left` and `right` are the records' `_record_address(record, ctx)[0]`, `notes_a` and `notes_b` their
    `_notes_designator(NOTES)` (RecordFeatures `record_address` and `notes_designator`)."""
    if left is None or right is None or left.numbers is None or right.numbers is None:
        return left, right
    other_has = (bool(right.designators) or notes_b is not None, bool(left.designators) or notes_a is not None)
    if notes_a and not left.designators and other_has[0]:
        left = replace(left, designators=(notes_a,), designator_kinds=("#",))
    if notes_b and not right.designators and other_has[1]:
        right = replace(right, designators=(notes_b,), designator_kinds=("#",))
    return left, right


def _suffix_only_differs(a, b):
    """Convention 16: same house number, street name and designators, both suffixes present and different."""
    left, right = _parse_address(a), _parse_address(b)
    if (left is None or right is None or left.numbers is None or right.numbers is None
            or left.intersection is not None or right.intersection is not None):
        return False
    return (left.numbers == right.numbers and left.name == right.name and left.designators == right.designators
            and not (left.direction and right.direction and left.direction != right.direction)
            and bool(left.suffix) and bool(right.suffix) and left.suffix != right.suffix)


def address_missing(value):
    """True for blank addresses, placeholders, and no-digit text outside the intersection rule."""
    return _parse_address(value) is None


# ---------------------------------------------------------------------------
# Disambiguation entries and the context
# ---------------------------------------------------------------------------

_ENTRY_SIDE_FIELDS = ("filing_year", "street_address", "apn", "jurs_tracking_id", "project_name",
                      "unit_cat", "tenure", "notes")
_RECORD_SIDE_COLUMNS = ("YEAR", "STREET_ADDRESS", "APN", "JURS_TRACKING_ID", "PROJECT_NAME", "UNIT_CAT",
                        "TENURE", "NOTES")
# `one_unit_concat_notes` is a one-unit verdict (it also concatenates the NOTES, which is not identity).
_ENTRY_VERDICT = {"one_unit": "one_unit", "one_unit_concat_notes": "one_unit", "two_units": "two_units",
                  "project_unit_reconcile": "project_unit_reconcile"}


def _raw(value):
    return "" if value is None or value is pd.NA or (not isinstance(value, str) and pd.isna(value)) else str(value)


def _record_side(record):
    """The raw fields an entry matches a record by, as written (YEAR as integer text)."""
    return (_norm_str(record.get("JURIS_NAME")), _norm_key("YEAR", record.get("YEAR")),
            *(_raw(record.get(c)) for c in _RECORD_SIDE_COLUMNS[1:]))


def _entry_side(entry, side):
    return (_norm_str(entry["juris"]), *(_raw(side[f]) for f in _ENTRY_SIDE_FIELDS))


def _load_case_entries(path):
    return load(path) if path is not None else load()


def load_disambiguation(path=None):
    """{frozenset of the two sides' raw fields: verdict} from `reference/disambiguation_cases.json` (or
    `path`). Read through `load`, which collapses duplicates and raises on
    contradictory entries; the stage and its date and count are not part of a record pair, so entries of
    one pair at several stages are one entry here, and a pair whose stages disagree raises ValueError."""
    index = {}
    for record in _load_case_entries(path):
        entry = record["raw"]
        key = frozenset((_entry_side(entry, entry["case"]), _entry_side(entry, entry["partner"])))
        verdict = _ENTRY_VERDICT[record["verdict"]]
        if index.setdefault(key, verdict) != verdict:
            raise ValueError("contradictory verdicts for one record pair: " + repr(sorted(key)))
    return index


class Context:
    """What a pair cannot know: the project-number keys of each (jurisdiction, filing year), the inner codes
    that are record-type labels of a jurisdiction (C6-13), and the disambiguation entries. Built by
    `build_context`."""

    def __init__(self, project_numbers=None, disambiguation=None, drop_codes=None, unit_letter_streets=None,
                 filing_ids=None, address_ids=None):
        self.unit_letter_streets = frozenset(unit_letter_streets or ())
        # (jurisdiction, house numbers, street name) -> permit key texts filed at that address in any filing (C6-26 guard)
        self.address_ids = dict(address_ids or {})
        self.filing_ids = dict(filing_ids or {})  # (jurisdiction, county, filing year) -> permit key texts (C6-26)
        # the same, inverted: permit key text -> the filings that hold it, so "some filing holds both ids" is a set
        # intersection instead of a scan of every filing in the state
        self.filings_of_id = defaultdict(set)
        for filing, ids in self.filing_ids.items():
            for key_text in ids:
                self.filings_of_id[key_text].add(filing)
        self.drop_codes = {k: frozenset(v) for k, v in (drop_codes or {}).items()}
        self.project_numbers = {
            k: _KeySet(v, self.drop_codes.get(k[0], frozenset())) for k, v in (project_numbers or {}).items()}
        self.disambiguation = dict(disambiguation or {})
        self._empty = {}

    def projects_of(self, record):
        scope = (_norm_str(record.get("JURIS_NAME")), _norm_key("YEAR", record.get("YEAR")))
        found = self.project_numbers.get(scope)
        if found is not None:
            return found
        codes = self.drop_codes.get(scope[0], frozenset())
        if codes not in self._empty:
            self._empty[codes] = _KeySet((), codes)
        return self._empty[codes]


def _different_addresses(addresses, parcels=None):
    """True when two of the addresses are different street addresses (relation `ne`). Two addresses that differ
    only in the suffix and whose records share a parcel are one address with a suffix entry error
    (convention 16), so they do not count."""
    pairs = list(dict.fromkeys(zip(addresses, parcels))) if parcels is not None else \
        [(a, frozenset()) for a in dict.fromkeys(addresses)]
    for i in range(len(pairs)):
        for j in range(i + 1, len(pairs)):
            if address_relation(pairs[i][0], pairs[j][0]) == "ne":
                if (pairs[i][1] & pairs[j][1]) and _suffix_only_differs(pairs[i][0], pairs[j][0]):
                    continue
                return True
    return False


def _parcel_digits(record):
    return frozenset(_apn_digits(_text_stripped(v).upper()) for v in (record.get("APN"), record.get("PRIOR_APN"))
                     if parcel_state(v) == "ok")


def _record_type_codes(tracking, juris, texts):
    """C6-13 census exception: inner codes of one jurisdiction whose ids differ only in the code and share an
    address (Fresno `-SDBP-` / `-MSFN-`, one house at two stages) are record-type labels and drop. Per record, in
    record order: `tracking` its JURS_TRACKING_ID, `juris` its `_norm_str(JURIS_NAME)`, `texts` its `_record_text`."""
    groups = {}
    for k in range(len(texts)):
        text = _text_stripped(tracking[k]).upper()
        if not re.search(r"\d-[A-Z]+-\d", text):
            continue
        for token in _split_tokens(text):
            codes = [m.group() for m in _LETTERS_ONLY_WORD.finditer(token) if _inner_code(token, m)]
            forms = _token_forms(token, _ALL_CODES) if len(codes) == 1 else None
            if forms is not None:
                groups.setdefault((juris[k], forms[1]), {}).setdefault(codes[0], []).append(texts[k])
    dropped = {}
    for (juris, _), by_code in groups.items():
        names = list(by_code)
        if any(address_relation(a, b) == "eq" for i, x in enumerate(names) for y in names[i + 1:]
               for a in by_code[x] for b in by_code[y]):
            dropped.setdefault(juris, set()).update(names)
    return dropped


def _street_key(record, address):
    return (_norm_str(record.get("JURIS_NAME")), address.numbers, address.name, address.suffix)


def _unit_letter_streets(texts, addresses, juris_names):
    """Convention 20: (jurisdiction, house numbers, street) of the records that carry a single-letter unit
    designator; a lone N, S, E or W after the suffix at such an address is a unit letter, not a directional.
    Per record: `texts` its `_record_text`, `addresses` its `_parse_address(record_text)`, `juris_names` its
    JURIS_NAME as entered."""
    streets = set()
    for text, address, juris in zip(texts, addresses, juris_names):
        if not text:
            continue
        if (address is not None and address.numbers is not None
                and any(len(d) == 1 and d.isalpha() for d in address.designators)):
            streets.add(_street_key({"JURIS_NAME": juris}, address))
    return streets


def _record_text(record):
    """The street text of a record with conventions 22 and 23 applied: on a mobile-home record a trailing 1 to 3
    digit number is the space designator; a missing address with a house number and a suffixed street in
    PROJECT_NAME takes that text as the address."""
    street = _text_stripped(record.get("STREET_ADDRESS"))
    parsed = _parse_address(street) if street else None
    if parsed is None:
        name = _text_stripped(record.get("PROJECT_NAME"))
        named = _parse_address(name) if name else None
        return name if named is not None and named.numbers is not None and named.suffix else street
    if _norm_str(record.get("UNIT_CAT")) == "MH" and parsed.numbers is not None and not parsed.designators:
        # the street part (before the first comma) ends in the space number: `19734 Avenue 18, Madera` has space 18
        head, comma, tail = street.strip().partition(",")
        match = re.fullmatch(r"(.*[A-Za-z]\S*|.*\D)\s+(\d{1,%d})" % _DESIGNATOR_MAX_DIGITS, head.strip())
        # a number right after HIGHWAY, HWY, ROUTE, RTE, SR or I- is the route, part of the street name
        if match and not re.search(r"(?:^|[\s,])(?:HIGHWAY|HWY|ROUTE|RTE|SR|I-|CR|COUNTY ROAD)$", match.group(1).upper()):
            return f"{match.group(1)} #{match.group(2)}{comma}{tail}"
    return street


def _record_address(record, ctx):
    """The parsed address of a record with convention 20 applied (a lone direction letter that is a unit)."""
    text = _record_text(record)
    address = _parse_address(text)
    if (ctx is not None and ctx.unit_letter_streets and address is not None and address.postdir
            and re.search(r"[\s,]([NSEW])\W*$", text.upper())):
        letters = _parse_address(text, unit_letters=True)
        if letters is not None and _street_key(record, letters) in ctx.unit_letter_streets:
            return letters, True
    return address, False


class _FrameRecords:
    """A frame's records as build_row_identity holds them: {column: array}, the row count, and their RecordFeatures.
    Not a list or tuple, so neither build_context nor the oracle reads it as a record sequence."""
    __slots__ = ("columns", "size", "features")

    def __init__(self, columns, size, features):
        self.columns, self.size, self.features = columns, size, features


def build_context(records, disambiguation=None):
    """The `Context` of `records` (an iterable of record mappings, a DataFrame, or a `_FrameRecords` from
    build_row_identity): a permit token is a
    project number when it appears on two or more different street addresses (relation `ne`) in one filing
    of a jurisdiction (R2a), and then it is a project number in every filing of that jurisdiction
    (convention, 2026-11-26). Tokens spelled differently but equal under item 2 (either form) are one token."""
    if isinstance(records, _FrameRecords):
        columns, size, features = records.columns, records.size, records.features
    else:
        if isinstance(records, pd.DataFrame):
            records = records.to_dict("records")
        elif not isinstance(records, (list, tuple)):
            records = list(records)
        columns, size = _columns_of(records), len(records)
        features = record_features(columns, size)
    missing = np.full(size, None, dtype=object)
    filing, texts = features.filing, features.record_text
    juris = [f[0] for f in filing]  # _norm_str(JURIS_NAME), by _filing's definition
    drop_codes = _record_type_codes(columns.get("JURS_TRACKING_ID", missing), juris, texts)
    # C6-8: a permit id read from PROJECT_NAME is tested for project-number status like a tracking-id token.
    tracking_keys = _declared(columns, size, ("JURS_TRACKING_ID", "JURIS_NAME"), lambda record: permit_key(
        record.get("JURS_TRACKING_ID"), _KeySet((), frozenset(drop_codes.get(_norm_str(record.get("JURIS_NAME")), ())))))
    name_keys = _per_distinct_value((columns.get("PROJECT_NAME", missing), texts),
                                    lambda name, text: _project_name_key(name, (), text))
    address_keys = _declared(columns, size, ("STREET_ADDRESS", "JURIS_NAME"), _address_key)
    parcels = _declared(columns, size, ("APN", "PRIOR_APN"), _parcel_digits)
    filing_ids = defaultdict(set)
    address_ids = defaultdict(set)
    seen = {}
    scopes = set()
    for k in range(size):  # record order: first-wins `seen`, then `by_form`
        scope = (filing[k][0], filing[k][2])  # (_norm_str(JURIS_NAME), _norm_key("YEAR", YEAR)), by _filing's definition
        scopes.add(scope)
        ids = [_key_text(key) for key in tracking_keys[k]]
        filing_ids[filing[k]].update(ids)
        if address_keys[k] is not None:
            address_ids[address_keys[k]].update(ids)
        for key in (*tracking_keys[k], *name_keys[k]):
            seen.setdefault(scope, []).append((key, texts[k], parcels[k]))
    project_keys = {}
    for scope, entries in seen.items():
        # union tokens that share a compact or a numeric form
        sets = _UnionFind()

        by_form = {}  # form -> {prefix: first entry}
        for i, (key, _, _) in enumerate(entries):
            for form in (("c", key[0]), ("n", key[1])):
                prefixes = by_form.setdefault(form, {})
                # J3 (S4 task 3): a project number is one id on several addresses, and across different addresses a
                # letters-only prefix difference is a different series, so only identical prefixes join
                if _key_prefix(key) in prefixes:
                    sets.union(i, prefixes[_key_prefix(key)])
                else:
                    prefixes[_key_prefix(key)] = i
        clusters = {}
        for i, (key, address, parcels) in enumerate(entries):
            members = clusters.setdefault(sets.find(i), ([], [], []))
            members[0].append(key)
            members[1].append(address)
            members[2].append(parcels)
        for keys, addresses, parcels in clusters.values():
            if _different_addresses(addresses, parcels):
                project_keys.setdefault(scope[0], set()).update(keys)
    projects = {scope: project_keys[scope[0]] for scope in scopes if scope[0] in project_keys}
    return Context(projects, disambiguation, drop_codes,
                   _unit_letter_streets(texts, features.address, columns.get("JURIS_NAME", missing)),
                   filing_ids, address_ids)


# ---------------------------------------------------------------------------
# The pair verdict
# ---------------------------------------------------------------------------

_LINKING_ADDRESS = frozenset({"eq", "pre", "umiss", "unit_ne"})


@dataclass(frozen=True)
class Relation:
    verdict: str          # SAME, NEAR, TWO_UNITS or UNRELATED
    evidence: tuple       # sorted from permit_differs, both_in_filing, case_file
    components: dict      # permit, parcel, address, category, tenure relation codes
    kinds: frozenset      # differing kinds among category, tenure, permit, parcel, unit_suffix
    route: str = ""       # `P7` for a project_unit_reconcile entry
    suffix_entry: bool = False  # convention 16: a suffix difference read as `pre` (parcel and permit equal)
    entry_rule: str = ""  # C6-11: `planning_vs_building` or `same_permit_twice` (one house entered twice)
    designator_equal: bool = False  # both records carry the same unit designator (C6-12 applied)
    permit_one_char: bool = False  # C6-26: the permit ids differ by one character and the pair reads as one home


def _filing(record):
    return (_norm_str(record.get("JURIS_NAME")), _norm_str(record.get("CNTY_NAME")), _norm_key("YEAR", record.get("YEAR")))



# ---------------------------------------------------------------------------
# C6-11: one house entered twice
# ---------------------------------------------------------------------------

_PLANNING_PATH = _THIS_DIR / "reference" / "planning_prefixes.json"
_PLANNING_KEYS = None
_ATTACHED_CATEGORIES = frozenset({"SFA", "2 TO 4", "5+"})
_PARCEL_SHAPED = re.compile(r"\d{3,4}(?:-\d{3,4}){2,3}")  # groups of 3 to 4 digits; a bare digit run is not


def _planning_keys():
    """{(jurisdiction, prefix key)} of the pinned planning and zoning case formats (reference data)."""
    global _PLANNING_KEYS
    if _PLANNING_KEYS is None:
        rows = json.loads(_PLANNING_PATH.read_text(encoding="utf-8"))["rows"]
        _PLANNING_KEYS = frozenset((r["juris"], r["key"]) for r in rows if r["class"] == "PLANNING")
    return _PLANNING_KEYS


def _prefix_key(token):
    """The letters before the first digit of an id token, or `#` plus its digit shape when it starts with a digit."""
    token = re.sub(r"^[^A-Z0-9]+", "", token.upper())
    match = re.match(r"[A-Z]+", token)
    if match:
        return match.group(0)
    return "#" + re.sub(r"[A-Z]+", "A", re.sub(r"\d+", lambda m: "9" * min(len(m.group()), 9), token))


def _entry_tokens(record, ctx):
    """(token, forms) of the record's permit ids for C6-11: project numbers, ids that are the record's own street
    address (text starting with its house number) and parcel-shaped ids are not permit ids."""
    text = _text_stripped(record.get("JURS_TRACKING_ID")).upper()
    if not text:
        return []
    projects = ctx.projects_of(record)
    house = re.match(r"\d+", _record_text(record))
    tokens = []
    for token in _split_tokens(text):
        token = token.strip()
        if (house and re.match(re.escape(house.group()) + r"\b", token)) or _PARCEL_SHAPED.fullmatch(token):
            continue
        forms = _token_forms(token, projects.drop_codes)
        if forms is not None and forms not in projects and all(forms != f for _, f in tokens):
            tokens.append((token, forms))
    return tokens


def _stage_cell(record, stage):
    """(date, count) of one stage of a record: the date as stripped text, the count as an int (0 when missing
    or not a number)."""
    _, date_col, count_col = STAGES[stage]
    return _text_stripped(record.get(date_col)), safe_int(record.get(count_col)) or 0


def _stage_cells(record):
    """The `_stage_cell` of every stage of a record, in STAGES order (what the stage predicates read)."""
    return tuple(_stage_cell(record, stage) for stage in STAGES)


class _DeclaredInputs(dict):
    """The columns a feature's scalar function declares it reads. Reading any other column raises KeyError: the
    declared columns are the key `_per_distinct_value` deduplicates on, so an undeclared read would be wrong for
    some rows."""

    def get(self, name, default=None):
        return self[name]


class RecordFeatures(NamedTuple):
    """Per-record facts `relate` reads (design D1), each from its scalar function. As built by `record_features`,
    each field is an array over the frame's rows; `stage_cells` is one array per stage, in STAGES order. `at(k)` gives
    the same fields at row k."""
    record_text: object        # S1-06 _record_text
    address: object            # S1-07 _parse_address(record_text)
    notes_designator: object   # S1-14 _notes_designator
    filing: object             # S1-04 _filing  (filing[0] is _norm_str(JURIS_NAME) by _filing's definition)
    unit_cat: object           # S1-13 _norm_str(UNIT_CAT)
    tenure: object             # S1-13 _norm_str(TENURE)
    misspelled_suffix: object  # S1-19 _MISSPELLED_SUFFIX.search(record_text.upper()) is not None
    stage_cells: tuple         # S1-05 _stage_cell(record, stage), one array per stage
    # built by context_features, after build_context (None until then)
    record_address: object = None  # S1-08 _record_address(record, ctx)[0]
    unit_letter: object = None     # S1-08 _record_address(record, ctx)[1]
    permit_keys: object = None     # S1-10 permit_key(JURS_TRACKING_ID, ctx.projects_of(record))
    name_keys: object = None       # S1-11 _project_name_key(PROJECT_NAME, ctx.projects_of(record), record_text)

    def at(self, k):
        """The fields at row k; `stage_cells` as the per-stage tuple, and None for a field that was not built."""
        return RecordFeatures._make(
            tuple(column[k] for column in self.stage_cells) if name == "stage_cells"
            else None if column is None else column[k]
            for name, column in zip(self._fields, self))


_RECORD_TEXT_INPUTS = ("STREET_ADDRESS", "PROJECT_NAME", "UNIT_CAT")
_FILING_INPUTS = ("JURIS_NAME", "CNTY_NAME", "YEAR")
_FEATURE_COLUMNS = tuple(dict.fromkeys((*_RECORD_TEXT_INPUTS, *_FILING_INPUTS, "NOTES", "TENURE",
                                        *(c for _, date, count in STAGES.values() for c in (date, count)))))
# what build_context reads besides the RecordFeatures inputs; the context features declare no further column
_CONTEXT_COLUMNS = tuple(dict.fromkeys((*_FEATURE_COLUMNS, "JURS_TRACKING_ID", "APN", "PRIOR_APN")))


def _columns_of(records):
    """{column name: object array of record.get(name)} of a sequence of record mappings, over the columns
    build_context and the RecordFeatures read. Assigned element by element: no dtype inference (2023 stays int,
    "" stays "")."""
    columns = {}
    for name in _CONTEXT_COLUMNS:
        column = np.empty(len(records), dtype=object)
        for k, record in enumerate(records):
            column[k] = record.get(name)
        columns[name] = column
    return columns


def _declared(columns, size, names, function):
    """`function(record)` of every row, once per distinct input (`_per_distinct_value`), where `record` holds only
    the declared columns `names` (`_DeclaredInputs`). A column absent from `columns` reads as missing."""
    missing = np.full(size, None, dtype=object)
    return _per_distinct_value(tuple(columns.get(n, missing) for n in names),
                               lambda *cells: function(_DeclaredInputs(zip(names, cells))))


def record_features(columns, size):
    """The RecordFeatures of `size` records given as {column name: array}. A column absent from `columns` reads as
    missing in every record, as `record.get` does. Each feature calls its scalar function once per distinct input
    (`_per_distinct_value`, so values `pd.factorize` puts in one class must give one result), on a mapping of only the
    columns it declares (`_DeclaredInputs`). The stage dates are whatever `columns` holds: build_row_identity passes
    `compared`, which holds the C6-24 interpreted dates."""
    missing = np.full(size, None, dtype=object)
    record_text = _declared(columns, size, _RECORD_TEXT_INPUTS, lambda record: _record_text(record))
    stage_cells = tuple(_declared(columns, size, (date, count), lambda record, stage=stage: _stage_cell(record, stage))
                        for stage, (_, date, count) in STAGES.items())
    return RecordFeatures(
        record_text,
        _per_distinct_value(record_text, lambda text: _parse_address(text)),
        _per_distinct_value(columns.get("NOTES", missing), lambda notes: _notes_designator(notes)),
        _declared(columns, size, _FILING_INPUTS, lambda record: _filing(record)),
        _per_distinct_value(columns.get("UNIT_CAT", missing), lambda value: _norm_str(value)),
        _per_distinct_value(columns.get("TENURE", missing), lambda value: _norm_str(value)),
        _per_distinct_value(record_text, lambda text: _MISSPELLED_SUFFIX.search(text.upper()) is not None),
        stage_cells)


def context_features(features, columns, size, ctx):
    """`features` (from `record_features(columns, size)`) with the fields that read the context `ctx` added:
    `record_address` and `unit_letter` (S1-08), `permit_keys` (S1-10) and `name_keys` (S1-11), each once per
    distinct input on its declared columns. `permit_key`, `_project_name_key` and `_record_address` are looked up
    by global name at call time (tests patch `permit_key`)."""
    missing = np.full(size, None, dtype=object)
    addressed = _declared(columns, size, ("STREET_ADDRESS", "PROJECT_NAME", "UNIT_CAT", "JURIS_NAME"),
                          lambda record: _record_address(record, ctx))
    record_address, unit_letter = np.empty(size, dtype=object), np.empty(size, dtype=object)
    for k, (address, letter) in enumerate(addressed):
        record_address[k], unit_letter[k] = address, letter
    permit_keys = _declared(columns, size, ("JURS_TRACKING_ID", "JURIS_NAME", "YEAR"),
                            lambda record: permit_key(record.get("JURS_TRACKING_ID"), ctx.projects_of(record)))
    scope_names = ("PROJECT_NAME", "JURIS_NAME", "YEAR")

    def name_key(*cells):  # the declared columns, then the record_text feature
        record = _DeclaredInputs(zip(scope_names, cells))
        return _project_name_key(record.get("PROJECT_NAME"), ctx.projects_of(record), cells[-1])

    name_keys = _per_distinct_value((*(columns.get(n, missing) for n in scope_names), features.record_text), name_key)
    return features._replace(record_address=record_address, unit_letter=unit_letter, permit_keys=permit_keys,
                             name_keys=name_keys)


_COMPLETION = tuple(STAGES).index("completion")


def _shared_completion(cells_a, cells_b):
    """One structure completes once: the same completion date with a count of 1 on both records. `cells_a` and
    `cells_b` are the records' `_stage_cells`."""
    (date_a, count_a), (date_b, count_b) = cells_a[_COMPLETION], cells_b[_COMPLETION]
    return bool(date_a and date_a == date_b and count_a == 1 == count_b)


def stage_limit_applies(cells_a, cells_b):
    """C6-11: the limit that a stage held by both records with different dates or counts leaves the pair to R-2
    and R4 does not apply when the records share a completion event. `cells_a` and `cells_b` are `_stage_cells`."""
    return _stage_values_differ(cells_a, cells_b) and not _shared_completion(cells_a, cells_b)


def _shared_stage_event(cells_a, cells_b):
    """The same stage with the same date and a count of 1 on both records (`_stage_cells`)."""
    for (date_a, count_a), (date_b, count_b) in zip(cells_a, cells_b):
        if date_a and date_a == date_b and count_a == 1 == count_b:
            return True
    return False


def _stage_values_differ(cells_a, cells_b):
    """Any stage held by both records with different dates or counts (a stage on one record only is fine)."""
    for (date_a, count_a), (date_b, count_b) in zip(cells_a, cells_b):
        if date_a and date_b and count_a > 0 and count_b > 0 and (date_a != date_b or count_a != count_b):
            return True
    return False


def _stage_dates_differ(cells_a, cells_b):
    """C6-25: both records hold one stage (a date and a count above 0) with different dates."""
    for (date_a, count_a), (date_b, count_b) in zip(cells_a, cells_b):
        if date_a and date_b and date_a != date_b and count_a > 0 and count_b > 0:
            return True
    return False


def _shares_stage(cells_a, cells_b):
    """C6-26: both records hold one stage (a date and a count above 0)."""
    for (date_a, count_a), (date_b, count_b) in zip(cells_a, cells_b):
        if date_a and date_b and count_a > 0 and count_b > 0:
            return True
    return False


def _filing_holds_differing_ids(keys_a, keys_b, ctx):
    """C6-25 across filings, the guard C6-26 has: some filing holds an id only `keys_a` has and an id only `keys_b` has."""
    own, other = _KeySet(keys_a), _KeySet(keys_b)
    only_a = [_key_text(k) for k in keys_a if k not in other]
    only_b = [_key_text(k) for k in keys_b if k not in own]
    return _some_filing_holds_both(only_a, only_b, ctx)


def _some_filing_holds_both(texts_a, texts_b, ctx):
    """Some filing holds an id of `texts_a` and an id of `texts_b` (key texts)."""
    index = ctx.filings_of_id
    filings_b = set()
    for y in texts_b:
        filings_b |= index.get(y, set())
    return bool(filings_b) and any(not filings_b.isdisjoint(index.get(x, ())) for x in texts_a)


def _address_key(record):
    """(jurisdiction, house numbers, street name) of a record's street address with a house number, else None."""
    address = _parse_address(_text_stripped(record.get("STREET_ADDRESS")).upper())
    if address is None or not address.numbers:
        return None
    return _norm_str(record.get("JURIS_NAME")), address.numbers, address.name


def _permit_one_char_apart(keys_a, keys_b, ctx, a, b):
    """C6-26: some id of one record is one inserted, deleted or substituted character from an id of the other, no
    filing holds both of those ids, and no filing holds at that address a third id one character from either (a run of
    consecutive permits is separate buildings: Indian Wells 46235 Amethyst Dr `-604`, `-605`, `-606`)."""
    address = _address_key(a)
    at_address = ctx.address_ids.get(address, ()) if address is not None else ()
    own, other = _KeySet(keys_a), _KeySet(keys_b)
    for x in keys_a:
        if x in other:
            continue
        for y in keys_b:
            if y in own or not _one_character_apart(_key_text(x), _key_text(y)):
                continue
            if _some_filing_holds_both((_key_text(x),), (_key_text(y),), ctx):
                continue
            pair = (_key_text(x), _key_text(y))
            if any(z not in pair and any(_one_character_apart(z, p) for p in pair) for z in at_address):
                continue
            return True
    return False


def _notes_differ(a, b):
    """Both NOTES non-blank and different after trim and case (J2's per-case verdicts decide those)."""
    first, second = (" ".join(_text_stripped(r.get("NOTES")).casefold().split()) for r in (a, b))
    return bool(first and second and first != second)


def _scope_tags(record):
    text = " ".join(_text_stripped(record.get(c)) for c in ("NOTES", "PROJECT_NAME")).upper()
    return {"jadu": bool(re.search(r"\bJADU\b", text)), "adu": bool(re.search(r"\bADU\b", text)),
            "addition": bool(re.search(r"\bADDITION\b", text)),
            "sf": frozenset(re.sub(r"\D", "", n) for n in re.findall(
                r"(\d[\d,]*)\s*(?:SF\b|SQ\.? ?FT|SQFT|SQUARE F)", text))}


def _scopes_differ(a, b):
    """NOTES or PROJECT_NAME name different scopes: a JADU against an ADU, different square footage, an addition
    against new construction."""
    left, right = _scope_tags(a), _scope_tags(b)
    jadu_only = lambda tags: tags["jadu"] and not tags["adu"]
    adu_only = lambda tags: tags["adu"] and not tags["jadu"]
    return ((jadu_only(left) and adu_only(right)) or (jadu_only(right) and adu_only(left))
            or (left["sf"] and right["sf"] and left["sf"] != right["sf"])
            or left["addition"] != right["addition"])


def _entry_rule(fa, fb, a, b, ctx, address, parcel, entry):
    """C6-11: `planning_vs_building` (a), `same_permit_twice` (b) or ''. Both need address `eq` with a house
    number, the same UNIT_CAT, a shared stage event, no `two_units` verdict and (through `eq`) no differing
    designators. `fa` and `fb` are the records' RecordFeatures rows."""
    if address != "eq" or entry == "two_units" or fa.unit_cat != fb.unit_cat:
        return ""
    left, right = _effective_addresses(fa.record_address, fb.record_address, fa.notes_designator, fb.notes_designator)
    if (left is None or right is None or left.numbers is None or right.numbers is None
            or left.intersection is not None or right.intersection is not None
            or not _shared_stage_event(fa.stage_cells, fb.stage_cells)):
        return ""
    tokens_a, tokens_b = _entry_tokens(a, ctx), _entry_tokens(b, ctx)
    if not tokens_a or not tokens_b:
        return ""
    relation = permit_relation(tuple(f for _, f in tokens_a), tuple(f for _, f in tokens_b))
    juris = fa.filing[0]
    planning = _planning_keys()
    sides = [{(juris, _prefix_key(t)) in planning for t, _ in tokens} for tokens in (tokens_a, tokens_b)]
    if (relation == "differs" and sorted(map(tuple, map(sorted, sides))) == [(False,), (True,)]
            and not stage_limit_applies(fa.stage_cells, fb.stage_cells)):  # R-2 and R4 decide a stage that holds different dates or counts
        return "planning_vs_building"
    keys_a, keys_b = (_KeySet(f for _, f in tokens) for tokens in (tokens_a, tokens_b))
    equal_sets = (all(f in keys_b for _, f in tokens_a) and all(f in keys_a for _, f in tokens_b))
    if (relation == "equal" and equal_sets and fa.filing == fb.filing and not _scopes_differ(a, b)
            and not stage_limit_applies(fa.stage_cells, fb.stage_cells) and not _notes_differ(a, b)
            and not (fa.unit_cat in _ATTACHED_CATEGORIES and parcel == "differs")):
        return "same_permit_twice"
    return ""


def relate(a, b, ctx, *, case_verdict=None, features=None):
    """The verdict on whether records `a` and `b` (mappings with the record-view columns) are one unit.

    A pair is linked only by a shared permit number or agreeing street addresses (`eq`, `pre`, `umiss`,
    `unit_ne`); different street addresses (`ne`) are different units unless a `one_unit` entry says
    otherwise, whatever the permit or parcel say. `SAME`: linked and nothing differs. `NEAR`: linked and
    differing only in category, tenure, permit, parcel or unit suffix; it becomes `TWO_UNITS` on evidence:
    both tracking ids hold permit keys and the keys are disjoint (`permit_differs`), both records in one
    filing (`both_in_filing`), or a `two_units` entry (`case_file`). A `one_unit` entry forces `SAME`; a
    `two_units` entry makes a linked `SAME` pair `TWO_UNITS`; a `project_unit_reconcile` entry leaves the
    verdict and sets `route` to `P7`. P4 supplies `case_verdict` only after an exact stage match.
    `features`: the two records' RecordFeatures rows (`RecordFeatures.at`), when the caller holds the frame's table
    (build_row_identity), with the `context_features` of `ctx`. Without it they are built from `a` and `b` by
    `record_features` and `context_features`, so a call on two plain mappings reads the same scalar functions."""
    if features is None:
        columns = _columns_of((a, b))
        table = context_features(record_features(columns, 2), columns, 2, ctx)
        features = (table.at(0), table.at(1))
    fa, fb = features
    text_a, text_b = fa.record_text, fb.record_text  # conventions 22 and 23: every rule reads the same address
    keys_a, keys_b = fa.permit_keys, fb.permit_keys
    if (fa.notes_designator is None and fb.notes_designator is None
            and not (ctx.unit_letter_streets and (fa.unit_letter or fb.unit_letter))):
        address = address_relation(text_a, text_b)
    else:
        address = _compare_addresses(*_effective_addresses(fa.record_address, fb.record_address,
                                                           fa.notes_designator, fb.notes_designator))
    parcel = parcel_relation(a.get("APN"), a.get("PRIOR_APN"), b.get("APN"), b.get("PRIOR_APN"))
    # J3: a letters-only prefix difference is formatting only at one street address with a house number and one
    # valid APN; anywhere else it is a different permit
    left_address, right_address = fa.address, fb.address
    # the address is `eq`, or `pre` when only a suffix or a locality tail is missing on one side (not a one-sided direction)
    same_address = (left_address is not None and right_address is not None and left_address.numbers is not None
                    and right_address.numbers is not None
                    and (address == "eq" or (address == "pre" and bool(left_address.direction) == bool(right_address.direction))))
    prefix_rule = "any" if same_address and parcel == "equal" else "identical"
    # C6-25: overlapping id sets are two projects within one filing; across filings only when both hold one stage
    # with different dates
    # or when any filing holds the ids that differ as separate records (the jurisdiction entered them as two)
    overlap_differs = (fa.filing == fb.filing or _stage_dates_differ(fa.stage_cells, fb.stage_cells)
                       or _filing_holds_differing_ids(keys_a, keys_b, ctx))
    permit = permit_relation(keys_a, keys_b, prefix_rule, overlap_differs)
    tracking_differs = permit == "differs"
    permit_one_char = False
    if (tracking_differs and fa.filing != fb.filing and address == "eq"
            and fa.unit_cat == fb.unit_cat and _shares_stage(fa.stage_cells, fb.stage_cells)
            and not _stage_values_differ(fa.stage_cells, fb.stage_cells)
            and _permit_one_char_apart(keys_a, keys_b, ctx, a, b)):
        permit, tracking_differs, permit_one_char = "equal", False, True  # C6-26
    if permit == "missing":
        # A PROJECT_NAME permit id is equality evidence only (openspec identity items 2 and 7): it can make
        # the permit `equal`, never `differs`.
        with_names = permit_relation(keys_a + fa.name_keys, keys_b + fb.name_keys, prefix_rule)
        permit = "equal" if with_names == "equal" else "missing"
    suffix_entry = (address == "ne" and permit == "equal" and parcel == "equal"
                    and _suffix_only_differs(text_a, text_b))
    if suffix_entry:
        address = "pre"
    # convention 16: the explicit misspelling `CICLE` read as `CIRCLE` is a suffix entry error on one side only
    suffix_entry = suffix_entry or (address in ("eq", "pre") and (not fa.misspelled_suffix) != (not fb.misspelled_suffix))
    components = {
        "permit": permit,
        "parcel": parcel,
        "address": address,
        "category": "equal" if fa.unit_cat == fb.unit_cat else "differs",
        "tenure": "equal" if fa.tenure == fb.tenure else "differs",
    }
    kinds = frozenset(
        [k for k in ("category", "tenure", "permit", "parcel") if components[k] == "differs"]
        + (["unit_suffix"] if address in ("umiss", "unit_ne") else []))
    entry = (_ENTRY_VERDICT[case_verdict] if case_verdict is not None
             else ctx.disambiguation.get(frozenset((_record_side(a), _record_side(b)))) if ctx.disambiguation
             else None)
    route = "P7" if entry == "project_unit_reconcile" else ""
    entry_rule = _entry_rule(fa, fb, a, b, ctx, address, parcel, entry)
    designator_equal = False
    if address in ("eq", "pre", "umiss", "unit_ne"):
        left, right = _effective_addresses(fa.record_address, fb.record_address, fa.notes_designator,
                                           fb.notes_designator)
        designator_equal = bool(left and right and left.designators and left.designators == right.designators)
    if entry_rule == "planning_vs_building":
        components["permit"], tracking_differs = "missing", False
        kinds = kinds - {"permit"}
    if entry == "one_unit":
        return Relation("SAME", (), components, kinds, route, suffix_entry, entry_rule, designator_equal, permit_one_char)
    linked = address in _LINKING_ADDRESS or (permit == "equal" and address != "ne")
    if not linked or address == "ne":
        return Relation("UNRELATED", (), components, kinds, route, suffix_entry, entry_rule, designator_equal, permit_one_char)
    if not kinds:
        if entry == "two_units":
            return Relation("TWO_UNITS", ("case_file",), components, kinds, route, suffix_entry, entry_rule, designator_equal, permit_one_char)
        return Relation("SAME", (), components, kinds, route, suffix_entry, entry_rule, designator_equal, permit_one_char)
    # C6-16: different valid APNs at an address that is only an intersection are evidence of two.
    left, right = fa.address, fb.address
    at_intersection = (left is not None and right is not None and left.intersection is not None
                       and right.intersection is not None and components["parcel"] == "differs")
    evidence = tuple(sorted(
        (["permit_differs"] if tracking_differs else [])
        + (["intersection_parcels_differ"] if at_intersection else [])
        + (["both_in_filing"] if fa.filing == fb.filing and not entry_rule else [])
        + (["case_file"] if entry == "two_units" else [])))
    return Relation("TWO_UNITS" if evidence else "NEAR", evidence, components, kinds, route, suffix_entry, entry_rule, designator_equal, permit_one_char)


# ---------------------------------------------------------------------------
# P4 frame-level identity evidence
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class IdentityEvidence:
    """Direct row relations and exact stage overrides keyed by 1-based source positions."""

    relations: dict
    groups: tuple
    case_verdicts: dict
    stage_relations: dict
    context: Context
    record_of: object = None  # source position -> record mapping, to relate a pair on demand
    unrelated: frozenset = frozenset()  # pairs that were compared and read UNRELATED (the table keeps no others)
    positions: tuple = ()  # every eligible source position
    content_of: object = None  # source position -> the whole row as a tuple of texts, in column order
    count_from: tuple = ()  # matched `count_from` entries (C6-18), only when build_row_identity is asked to match them
    each_row_counts: tuple = ()  # matched `each_row_counts` entries, under the same condition
    stage_counts: tuple = ()  # matched `stage_counts` entries (S4 task 5), under the same condition


def _match_stage_sides(frame, columns, wanted):
    """{(jurisdiction, stage, side): [1-based offsets]} of the frame's records whose raw values equal a wanted side.
    `wanted` is {(jurisdiction, street_address): {stage: {side tuple in the loader's SIDE_FIELDS order}}}."""
    row_fields = dict(zip(_ENTRY_SIDE_FIELDS, _RECORD_SIDE_COLUMNS))
    stage_fields = {}
    for stage, (_, date, count) in STAGES.items():
        field_columns = row_fields | {"stage_date": date, "stage_count": count}
        stage_fields[stage] = tuple(field_columns[field] for field in SIDE_FIELDS)
    case_columns = columns | {
        name: frame[name].to_numpy(copy=False)
        for _, date, count in STAGES.values()
        for name in (date, count) if name in frame
    }
    matched = defaultdict(list)
    for offset, (jurisdiction, address) in enumerate(zip(columns["JURIS_NAME"], columns["STREET_ADDRESS"])):
        jurisdiction = _raw(jurisdiction)
        stage_sides = wanted.get((jurisdiction, _raw(address)))
        if stage_sides is None:
            continue
        for stage, sides in stage_sides.items():
            side = tuple(_raw(case_columns[name][offset]) if name in case_columns else ""
                         for name in stage_fields[stage])
            if side in sides:
                matched[(jurisdiction, stage, side)].append(offset + 1)
    return matched


def _matching_stage_cases(frame, columns, entries):
    """Match filed case sides by the loader's exact keys before pairing their source rows."""
    address_field = SIDE_FIELDS.index("street_address")
    wanted = defaultdict(lambda: defaultdict(set))
    for entry in entries:
        _, jurisdiction, stage, sides = entry["identity"]
        for side in sides:
            wanted[(jurisdiction, side[address_field])][stage].add(side)
    matched = _match_stage_sides(frame, columns, wanted)
    verdicts = {}
    for entry in entries:
        _, jurisdiction, stage, sides = entry["identity"]
        sources = [matched[(jurisdiction, stage, side)] for side in sides]
        pairs = combinations(sources[0], 2) if len(sources) == 1 else product(*sources)
        for a, b in pairs:
            if a != b and _norm_str(columns["CNTY_NAME"][a - 1]) == _norm_str(columns["CNTY_NAME"][b - 1]):
                verdicts[(min(a, b), max(a, b), stage)] = entry["verdict"]
    return verdicts


def match_count_from(frame, entries, source_positions=None):
    """Match every side of the `count_from` entries (`load_count_from`) to the one
    record of `frame` holding its raw values, and check the side's `src` against that record's source position
    (`source_positions`, one per frame row; default the 1-based row). A side that matches no record or several
    raises ValueError, and so does a `src` that is not the matched record's position. `src` never selects a record.
    Returns [{"juris", "stage", "counted": src, "copies": [src, ...], "reason", "source"}] with source positions.
    Applying the entries to cells is the stage-level engine's work."""
    positions = tuple(range(1, len(frame) + 1)) if source_positions is None else tuple(source_positions)
    columns = {name: frame[name].to_numpy(copy=False) for name in ("JURIS_NAME", "CNTY_NAME", *_RECORD_SIDE_COLUMNS) if name in frame}
    address_field = SIDE_FIELDS.index("street_address")
    sides_of = lambda e: [e["counted"], *e["copies"]]
    wanted = defaultdict(lambda: defaultdict(set))
    for e in entries:
        for side in sides_of(e):
            wanted[(e["juris"], _raw(side["street_address"]))][e["stage"]].add(side_key(side))
    matched = _match_stage_sides(frame, columns, wanted)
    result = []
    for e in entries:
        found = []
        for side in sides_of(e):
            offsets = matched.get((e["juris"], e["stage"], side_key(side)), [])
            where = f'{e["juris"]} {e["stage"]} {side["street_address"]!r} (src {side["src"]})'
            if len(offsets) != 1:
                raise ValueError(f"count_from side matches {len(offsets)} records, not one: {where}")
            if positions[offsets[0] - 1] != side["src"]:
                raise ValueError(f"count_from src {side['src']} is not the matched record {positions[offsets[0] - 1]}: {where}")
            found.append(positions[offsets[0] - 1])
        result.append({"juris": e["juris"], "stage": e["stage"], "counted": found[0], "copies": found[1:],
                       "reason": e["reason"], "source": e["source"]})
    return result


def match_stage_counts(frame, entries, source_positions=None):
    """Match every row of the `stage_counts` entries (`load_stage_counts`) to the one
    record of `frame` holding its raw values; records identical in every side field all match, and the row's `src`
    must be one of them (it names which).
    Returns [{"juris", "stage", "case_id", "rows": [(src, counted, year)], "source"}]."""
    positions = tuple(range(1, len(frame) + 1)) if source_positions is None else tuple(source_positions)
    columns = {name: frame[name].to_numpy(copy=False) for name in ("JURIS_NAME", "CNTY_NAME", *_RECORD_SIDE_COLUMNS) if name in frame}
    wanted = defaultdict(lambda: defaultdict(set))
    for e in entries:
        for side in e["rows"]:
            wanted[(e["juris"], _raw(side["street_address"]))][e["stage"]].add(side_key(side))
    matched = _match_stage_sides(frame, columns, wanted)
    result = []
    for e in entries:
        rows, published = [], []
        for side in e["rows"]:
            offsets = matched.get((e["juris"], e["stage"], side_key(side)), [])
            where = f'{e["case_id"]} {e["juris"]} {e["stage"]} {side["street_address"]!r} (src {side["src"]})'
            # records identical in every side field (a copy differing only in another column) all match: the row's
            # `src` must be one of them, and names which
            if side["src"] not in {positions[o - 1] for o in offsets}:
                raise ValueError(f"stage_counts src {side['src']} is not among the {len(offsets)} matched records: {where}")
            rows.append((side["src"], side["counted"], side.get("year"), side.get("counted_on")))
            if "published" in side:  # S4-1 running total: the count and tiers the row publishes
                published.append((side["src"], e["stage"], side["published"], side.get("tiers", {}), e["case_id"]))
        result.append({"juris": e["juris"], "stage": e["stage"], "case_id": e["case_id"], "rows": rows, "source": e["source"],
                       "published": published})
    return result


def match_each_row_counts(frame, entries, source_positions=None):
    """Count the records of `frame` whose jurisdiction and raw fields equal each `each_row_counts` entry's `site`
    (`load_each_row_counts`; the stage's date and count columns are the ones of
    the entry's stage) and raise ValueError when the number is not the entry's `rows`. Returns
    [{"juris", "stage", "rows", "srcs": [source positions], "reason", "source"}]. Applying the entries to cells is
    the stage-level engine's work."""
    positions = tuple(range(1, len(frame) + 1)) if source_positions is None else tuple(source_positions)
    text = {}

    def column(name):
        if name not in text:
            text[name] = frame[name].fillna("").astype(str).to_numpy()
        return text[name]

    row_fields = dict(zip(_ENTRY_SIDE_FIELDS, _RECORD_SIDE_COLUMNS))
    result = []
    for e in entries:
        _, date_col, count_col = STAGES[e["stage"]]
        columns = row_fields | {"stage_date": date_col, "stage_count": count_col}
        mask = column("JURIS_NAME") == e["juris"]
        for field in SITE_FIELDS:
            mask = mask & (column(columns[field]) == _raw(e["site"][field]))
        found = [positions[i] for i in mask.nonzero()[0]]
        if len(found) != e["rows"]:
            raise ValueError(f'each_row_counts matches {len(found)} records, not {e["rows"]}: {e["juris"]} {e["stage"]} '
                             f'{e["site"]["street_address"]!r}')
        result.append({"juris": e["juris"], "stage": e["stage"], "rows": e["rows"], "srcs": found,
                       "reason": e["reason"], "source": e["source"]})
    return result


def _address_blocks(raw):
    """Use parsed street names and number sets as candidate keys."""
    address = _parse_address(raw)
    if address is None:
        return ()
    if address.intersection is not None:
        return (("intersection", address.intersection),)
    if address.numbers is None:
        return (("unnumbered", address.text),)
    name = "".join(address.name)
    if not address.fused_street:
        blocks = [("numbered", address.numbers, name)]
        if len(address.name) >= 2 and address.name[-1] in _SUFFIX:
            # convention 16: a street name that ends in a suffix word may be the other record's name with its
            # suffix missing (`7920 Great Cir` against `7920 Great Circle Dr.`)
            blocks.append(("numbered", address.numbers, "".join(address.name[:-1])))
        if address.locality_tail and not address.suffix:
            # convention 25(a): the name may end in the city, so each front of it is a candidate street
            blocks.extend(("numbered", address.numbers, "".join(address.name[:k])) for k in range(1, len(address.name)))
        return tuple(blocks)

    # A fused spelling may include the normal comparator's directions and suffix.
    names = {name}
    fused = "".join((address.predir, *address.name, address.postdir))
    directions = set(_COMPASS.values()) | {""}
    for head in directions:
        if not fused.startswith(head):
            continue
        rest = fused.removeprefix(head)
        for tail in directions:
            if rest.endswith(tail):
                street = rest.removesuffix(tail)
                names.add(street)
                names.update(street.removesuffix(suffix) for suffix in _SUFFIX if street.endswith(suffix))
    return tuple(("numbered", address.numbers, name) for name in sorted(names))


def _blocked_pairs(features):
    """`(later, earlier)` 1-based record pairs, as ints, that share a blocking key, sorted by later, then earlier.

    A record's keys are its permit and project-name keys in both forms and its `_address_blocks`, each under the
    first two characters of its filing. Keys are interned to ids only to group records; the order never reads an id,
    because ids follow set iteration order, which varies with the hash seed."""
    size = len(features.record_text)
    address_blocks = _per_distinct_value(features.record_text, _address_blocks)
    ids = {}
    holders, key_ids = array("q"), array("q")
    for k in range(size):
        scope = features.filing[k][:2]
        permits = features.permit_keys[k] + features.name_keys[k]
        keys = {(scope, "permit", form, value)
                for permit in permits for form, value in enumerate(permit[:2])}
        keys.update((scope, *block) for block in address_blocks[k])
        for key in keys:
            holders.append(k + 1)
            key_ids.append(ids.setdefault(key, len(ids)))
    del ids, address_blocks
    holders, key_ids = np.frombuffer(holders, dtype=np.int64), np.frombuffer(key_ids, dtype=np.int64)
    order = np.lexsort((holders, key_ids))
    holders, key_ids = holders[order], key_ids[order]
    starts = np.flatnonzero(np.r_[True, key_ids[1:] != key_ids[:-1]])
    run_start = np.repeat(starts, np.diff(np.r_[starts, len(key_ids)]))
    rank = np.arange(len(key_ids)) - run_start          # the number of earlier holders in the record's run
    later = np.repeat(holders, rank)
    offsets = np.arange(rank.sum()) - np.repeat(np.cumsum(rank) - rank, rank)
    earlier = holders[np.repeat(run_start, rank) + offsets]
    pairs = np.unique(later * (size + 1) + earlier)
    return zip((pairs // (size + 1)).tolist(), (pairs % (size + 1)).tolist())


def _stripped_column(values):
    """`_text_stripped` of every cell of a column, as a list. A column of text or of integers is converted once per
    distinct value (equal values of one such type have one text); any other column cell by cell."""
    codes, uniques = pd.factorize(values)
    kinds = {type(value) for value in uniques}
    if kinds <= {str} or (kinds and all(issubclass(kind, (int, np.integer)) and not issubclass(kind, (bool, np.bool_))
                                        for kind in kinds)):
        return _per_distinct_value(values, _text_stripped).tolist()  # a missing cell is the empty string
    return [_text_stripped(value) for value in values]


def build_row_identity(frame, disambiguation_path=None, *, source_positions=None, interpreted=None, match_count_entries=False):
    """P4 evidence for eligible records. Connected groups narrow searches for direct relations.

    Address and permit keys discover unit candidates. A parcel or ordinary project-name value
    alone cannot link rows. Exact case-file matches can introduce pairs across address blocks.
    Stage overrides are separate from ordinary direct relations so P5 and P6 can apply them only
    to the matched stage. Supply the eligible rows' 1-based prefilter positions after P2 filtering.
    Without them, source positions refer to input order, independent of DataFrame labels.
    `interpreted` maps (1-based row of `frame`, stage) to an interpreted date (C6-24): the records the pair rules read
    hold it in place of the entered date, while case-file matching keeps the entered dates.
    `match_count_entries`: match the `count_from` and `each_row_counts` entries to the frame strictly
    (`match_count_from`: a side with no record, several records or a wrong `src` raises; `match_each_row_counts`:
    a record count other than `rows` raises) and expose them as `IdentityEvidence.count_from` and
    `.each_row_counts`. The full input asks for this; a partial frame (a unit test's few rows) cannot hold every
    side, so it is off by default.
    """
    stage_columns = tuple(c for _, date, count in STAGES.values() for c in (date, count))
    names = ("JURIS_NAME", "CNTY_NAME", "PRIOR_APN", *_RECORD_SIDE_COLUMNS, *stage_columns)
    columns = {name: frame[name].to_numpy(copy=False) for name in names if name in frame}

    compared = dict(columns)
    for (row, stage), date in (interpreted or {}).items():
        date_col = STAGES[stage][1]
        if compared[date_col] is columns[date_col]:
            compared[date_col] = columns[date_col].copy()
        compared[date_col][row - 1] = date

    def row_at(src):
        return {name: values[src - 1] for name, values in compared.items()}

    base = record_features(compared, len(frame))

    sources = range(1, len(frame) + 1)
    if source_positions is None:
        source_positions = sources
    else:
        source_positions = tuple(source_positions)
        if len(source_positions) != len(frame):
            raise ValueError("source_positions must have one position per eligible row")
    ctx = build_context(_FrameRecords(compared, len(frame), base))
    features = context_features(base, compared, len(frame), ctx)
    entries = _load_case_entries(disambiguation_path)
    count_entries, each_row_entries = (), ()
    if match_count_entries:
        path = [] if disambiguation_path is None else [disambiguation_path]
        count_entries = tuple(match_count_from(frame, load_count_from(*path), source_positions))
        each_row_entries = tuple(match_each_row_counts(frame, load_each_row_counts(*path), source_positions))
    matched_cases = _matching_stage_cases(frame, columns, entries) if len(frame) and entries else {}
    sets = _UnionFind()

    relations = {}
    unrelated = set()
    for src, other in _blocked_pairs(features):
        relation = relate(row_at(other), row_at(src), ctx, features=(features.at(other - 1), features.at(src - 1)))
        if relation.verdict != "UNRELATED":
            relations[(source_positions[other - 1], source_positions[src - 1])] = relation
        else:
            unrelated.add((source_positions[other - 1], source_positions[src - 1]))
        if relation.verdict == "SAME":
            sets.union(src, other)

    case_verdicts = {}
    stage_relations = {}
    for (a, b, stage), verdict in sorted(matched_cases.items()):
        row_a, row_b = row_at(a), row_at(b)
        pair = (source_positions[a - 1], source_positions[b - 1])
        pair_features = (features.at(a - 1), features.at(b - 1))
        if pair not in relations:
            relations[pair] = relate(row_a, row_b, ctx, features=pair_features)
        key = (*pair, stage)
        case_verdicts[key] = verdict
        relation = relate(row_a, row_b, ctx, case_verdict=verdict, features=pair_features)
        stage_relations[key] = relation
        if relation.verdict == "SAME":
            sets.union(b, a)

    groups = defaultdict(list)
    for src in sources:
        groups[sets.find(src)].append(source_positions[src - 1])
    by_position = {position: src for src, position in zip(sources, source_positions)}
    all_columns = [frame[name].to_numpy(copy=False) for name in frame]
    contents = []  # every row's cells as stripped text, built on the first call

    def content_of(position):
        if not contents:
            contents.extend(zip(*(_stripped_column(column) for column in all_columns)))
        return contents[by_position[position] - 1]

    return IdentityEvidence(relations, tuple(map(tuple, groups.values())), case_verdicts, stage_relations, ctx,
                            lambda position: row_at(by_position[position]), frozenset(unrelated),
                            tuple(source_positions), content_of, count_entries, each_row_entries)


def _set_paths(base_dir: Path, output_dir: Path | None = None, input_path: Path | None = None) -> None:
    global _input_dir
    global _output_dir
    global apr_path
    global cleaned_path
    _input_dir = Path(base_dir).resolve()
    _output_dir = Path(output_dir).resolve() if output_dir is not None else _input_dir

    apr_path = Path(input_path).resolve() if input_path is not None else _input_dir / "tablea2.csv"
    cleaned_path = _output_dir / "tablea2_cleaned_parsefilter_repair.csv"


_set_paths(_REPO_ROOT)

_A2_REQUIRED_HEADERS = {"A2_1_ID", "A2_18_Affordable"}
_XLSM_TO_APR_PHASE = tuple(zip(("A2_6_Units", "A2_9_Units", "A2_10_Units"), PHASE_APR_COLS))

# Workbook phase date -> APR date column. The validator imports this (single source).
XLSM_TO_APR_DATE = (
    ("A2_5_Date", "ENT_APPROVE_DT1"),
    ("A2_8_Date", "BP_ISSUE_DT1"),
    ("A2_10_Date", "CO_ISSUE_DT1"),
)

IDENTITY_KEY_COLS = ["JURIS_NAME", "CNTY_NAME", "YEAR", "APN", "STREET_ADDRESS", "JURS_TRACKING_ID"]

def _row_date_phase_status(row):
    """`_date_phase_status` of one record (a mapping of column -> value): (has_mismatch, has_match,
    first mismatching label or None). The consumer is `workbook_rows_missing`, which judges workbook rows."""
    columns = ("YEAR", *(c for date_col, count_col, _ in _DATE_CHECK_CONFIG for c in (date_col, count_col)))
    mismatch, match, label = _date_phase_status(pd.DataFrame([{c: row.get(c) for c in columns}]))
    return bool(mismatch[0]), bool(match[0]), label[0] or None


def _normalize_phase_date(value):
    """Return a full calendar date; accept ISO dates/times and explicit US dates only."""
    if pd.isna(value):
        return None
    text = str(value).strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?)?", text):
            return datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
        if re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}", text):
            return datetime.strptime(text, "%m/%d/%Y").date().isoformat()
    except ValueError:
        pass
    return None


_OTHER_LINE_SEPARATORS = re.compile("[\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")


def _repair_stream(raw_path, out_path):
    """Repair known structural quote corruption line by line; the file is never held whole.

    Reads `raw_path` (utf-8, `errors="replace"`, universal newlines: CRLF and a bare CR become "\n", as
    `Path.read_text` did, so the repaired text is the one today's code builds) with one line of
    lookahead. `out_path` is written, line by line, only from the first changed line on (the unchanged
    lines before it are copied then); a file no rule changes leaves no `out_path`. Per line, in this order:
    - opener (comma, quote, two backslashes, two quotes) becomes a field holding one literal
      quote (comma plus four quotes); its line number goes in `opener_lines` so the record stage can
      decide where that quote is kept;
    - host closer: when raw line i+1 is a closer line (JURIS followed by three quotes), the
      last "two backslashes + two quotes" that ends a field on line i becomes three quotes
      (an escaped quote and the closing quote), so line i no longer swallows line i+1;
    - closer: JURIS followed by three quotes at the start of a line is reduced to JURIS.

    Every closer line that still parses to fewer fields than the header becomes a truncated row (a
    dict of the header's columns plus `_source_line` and `_parsed_len`), in line order.

    Returns (n_openers, n_closers, closer_lines, host_closer_repairs, opener_lines, truncated_rows,
    fired). `fired` is False when no rule changed any line, and then `out_path` was never written.
    """
    quote, backslash = chr(34), chr(92)
    opener = "," + quote + backslash + backslash + quote + quote
    closer_pattern = re.compile(r"^([A-Z][A-Z ]*?)" + quote * 3 + r"([,\n\r])")
    host_token = re.compile(re.escape(backslash * 2 + quote * 2) + r"(?=[,\r\n]|$)")
    closer_lines, opener_lines, truncated_rows = set(), set(), []
    replaced_openers = replaced_closers = host_closer_repairs = 0
    header = None
    dst = None
    with open(raw_path, encoding="utf-8", errors="replace") as src:
        lines = iter(src)
        line = next(lines, None)
        line_no = 0
        while line is not None:
            line_no += 1
            following = next(lines, None)
            if _OTHER_LINE_SEPARATORS.search(line):
                raise ValueError(f"line {line_no} holds a str.splitlines separator other than newline; "
                                 "the repair numbers lines by newline and would disagree with today's numbering")
            cursor, out = 0, []
            while True:
                pos = line.find(opener, cursor)
                if pos == -1:
                    out.append(line[cursor:])
                    break
                after = pos + len(opener)
                if after < len(line) and line[after] == " ":
                    out.append(line[cursor:after])
                    cursor = after
                    continue
                out.append(line[cursor:pos])
                out.append("," + quote * 4)
                cursor = after
                replaced_openers += 1
                opener_lines.add(line_no)
            repaired = "".join(out)
            if following is not None and closer_pattern.match(following):
                hosts = list(host_token.finditer(repaired))
                if hosts:
                    last = hosts[-1]
                    repaired = repaired[:last.start()] + quote * 3 + repaired[last.end():]
                    host_closer_repairs += 1
            repaired, n_close = closer_pattern.subn(r"\1\2", repaired)
            if n_close:
                replaced_closers += n_close
                closer_lines.add(line_no)
            if dst is None and repaired != line:  # first change: copy the unchanged lines before it, then follow
                dst = open(out_path, "w", encoding="utf-8", newline="")
                with open(raw_path, encoding="utf-8", errors="replace") as head:
                    dst.writelines(itertools.islice(head, line_no - 1))
            if dst is not None:
                dst.write(repaired)
            body = repaired[:-2] if repaired.endswith("\r\n") else repaired[:-1] if repaired[-1:] in "\r\n" else repaired
            if line_no == 1:
                header = next(csv.reader(io.StringIO(body)))
            elif n_close:
                row = next(csv.reader(io.StringIO(body)))
                if 0 < len(row) < len(header):
                    rec = dict(zip(header, row + [""] * (len(header) - len(row))))
                    rec["_source_line"] = line_no
                    rec["_parsed_len"] = len(row)
                    truncated_rows.append(rec)
            line = following
    if dst is not None:
        dst.close()
    fired = bool(replaced_openers or replaced_closers or host_closer_repairs)
    return (replaced_openers, replaced_closers, closer_lines, host_closer_repairs, opener_lines,
            truncated_rows, fired)


def _record_map(path, width):
    """Pass A: one lazy `csv.reader` pass over the file at `path`; nothing but numbers is kept.

    Returns (start, end, widths, overwide, cr_records): for every non-empty record after the header, its
    first and last physical line (1-based, `reader.line_num`) and its field count, as int64 arrays;
    `(start_line, fields)` for each record wider than `width` (the only field lists retained); and the
    number of records holding a carriage return inside a field (a CR that is not the record's own
    terminator). A NUL byte anywhere stops the pass with an error naming its line: pandas would blank it.
    """
    starts, ends, widths, overwide = array("q"), array("q"), array("q"), []
    seen = {"lines": 0, "cr_lines": 0, "last_cr": 0}

    def counted(fh):
        for line in fh:
            seen["lines"] += 1
            if "\x00" in line:
                raise ValueError(f"line {seen['lines']} of {path} holds a NUL byte, which pandas would drop silently")
            seen["last_cr"] = int(line.endswith("\r") or line.endswith("\r\n"))
            seen["cr_lines"] += seen["last_cr"]
            yield line

    cr_records = 0
    with open(path, encoding="utf-8", errors="replace", newline="") as fh:
        reader = csv.reader(counted(fh))
        next(reader)
        previous, cr_before = reader.line_num, seen["cr_lines"]
        for fields in reader:
            if seen["cr_lines"] - cr_before - seen["last_cr"] > 0:  # a CR-ended line inside the record
                cr_records += 1
            cr_before = seen["cr_lines"]
            if fields:
                starts.append(previous + 1)
                ends.append(reader.line_num)
                widths.append(len(fields))
                if len(fields) > width:
                    overwide.append((previous + 1, fields))
            previous = reader.line_num
    as_array = lambda a: np.frombuffer(a, dtype=np.int64) if len(a) else np.empty(0, dtype=np.int64)
    return as_array(starts), as_array(ends), as_array(widths), overwide, cr_records


def _count_csv_rows(path):
    """Count valid data rows in the CSV file at `path` (rows matching the header column count)."""
    with open(path, encoding="utf-8", errors="replace", newline="") as fh:
        expected_len = len(next(csv.reader(fh)))
    return int((_record_map(path, expected_len)[2] == expected_len).sum())


def _to_workbook_stem(juris_name):
    s = re.sub(r"[^A-Za-z0-9]+", "", str(juris_name or ""))
    return s.strip()


def _resolve_workbook_path(row):
    year = _norm_key("YEAR", row.get("YEAR", ""))
    juris = _to_workbook_stem(row.get("JURIS_NAME", ""))
    if not year or not juris:
        return None
    candidate = _THIS_DIR / f"{juris}{year}.xlsm"
    return candidate if candidate.exists() else None


def _load_a2_rows_with_indexes(workbook_path, cache):
    cached = cache.get(str(workbook_path))
    if cached is not None:
        return cached
    # Only a blank cell is missing: a literal "N/A" or "None" the form holds stays text.
    rows_raw = pd.read_excel(workbook_path, sheet_name="Table A2", header=None, dtype=str, keep_default_na=False)
    header_idx = None
    header_names = None
    for idx in range(min(80, len(rows_raw))):
        row_vals = [str(v).strip() if not pd.isna(v) else "" for v in rows_raw.iloc[idx].tolist()]
        if _A2_REQUIRED_HEADERS.issubset(set(row_vals)):
            header_idx = idx
            header_names = row_vals
            break
    if header_idx is None:
        result = {"rows": [], "id_map": {}, "pair_map": {}, "apn_map": {}}
        cache[str(workbook_path)] = result
        return result
    data = rows_raw.iloc[header_idx + 1 :].copy()
    data.columns = header_names
    rows = []
    id_map = {}
    pair_map = {}
    apn_map = {}
    for raw_excel_idx, rec in data.iterrows():
        row = {k: ("" if pd.isna(v) else str(v).strip()) for k, v in rec.to_dict().items() if str(k).strip()}
        if not any(row.values()):
            continue
        row["__excel_row_number"] = int(raw_excel_idx) + 1
        rows.append(row)
        key_id = _norm_id(row.get("A2_1_ID", ""))
        key_apn = _norm_id(row.get("A2_1_Current", ""))
        key_addr = _norm_str(row.get("A2_1_Address", ""))
        if key_id:
            id_map.setdefault(key_id, []).append(row)
        if key_apn:
            apn_map.setdefault(key_apn, []).append(row)
        if key_apn or key_addr:
            pair_map.setdefault((key_apn, key_addr), []).append(row)
    result = {"rows": rows, "id_map": id_map, "pair_map": pair_map, "apn_map": apn_map}
    cache[str(workbook_path)] = result
    return result


# Form code -> published-CSV word for TENURE. Judgment input; re-measured 2026-11-19
# from 2,733 matched workbook/CSV rows (the nine workbooks' Table A2 rows, read as text,
# against the raw tablea2.csv; key: jurisdiction and reporting year from the workbook file
# name, APN, tracking ID, address, unique on both sides; literal "N/A" text counts as a
# key part): O->Owner 2,343, R->Renter 390, no exceptions. The template validator imports
# this constant (single source) so that the recovered rows and the validator agree with the
# published CSV's vocabulary.
FORM_TO_CSV_TENURE = {"R": "Renter", "O": "Owner"}
_TIERS_NEW_IN_2025 = frozenset(("aLow", "eLow"))


def map_a2_row_to_apr_record(a2_row, identity_row):
    tenure = a2_row.get("A2_3_Tenure", "")
    mapped = {
        "APN": a2_row.get("A2_1_Current", ""),
        "STREET_ADDRESS": a2_row.get("A2_1_Address", ""),
        "PROJECT_NAME": a2_row.get("A2_1_Name", ""),
        "JURS_TRACKING_ID": a2_row.get("A2_1_ID", ""),
        "UNIT_CAT": a2_row.get("A2_2_Unit", ""),
        "TENURE": FORM_TO_CSV_TENURE.get(tenure, tenure),
        "EXTR_LOW_INCOME_UNITS": a2_row.get("A2_13_xLow", ""),
        "APPROVE_SB35": a2_row.get("A2_14_Stream", ""),
        "INFILL_UNITS": a2_row.get("A2_15_Infill", ""),
        "FIN_ASSIST_NAME": a2_row.get("A2_16_Assist", ""),
        "DR_TYPE": a2_row.get("A2_17_Deed", ""),
        "NO_FA_DR": a2_row.get("A2_18_Affordable", ""),
        "TERM_AFF_DR": a2_row.get("A2_19_Terms", ""),
        "DEM_DES_UNITS": a2_row.get("A2_20_Units", ""),
        "DEM_OR_DES_UNITS": a2_row.get("A2_20_Dest", ""),
        "DEM_DES_UNITS_OWN_RENT": a2_row.get("A2_20_Demo", ""),
        "DENSITY_BONUS_TOTAL": a2_row.get("A2_22_DB", ""),
        "DENSITY_BONUS_NUMBER_OTHER_INCENTIVES": a2_row.get("A2_23_DB", ""),
        "DENSITY_BONUS_INCENTIVES": a2_row.get("A2_24_DB", ""),
        "DENSITY_BONUS_RECEIVE_REDUCTION": a2_row.get("A2_25_DB", ""),
        "NOTES": a2_row.get("A2_21_Notes", ""),
    }
    for xlsm_key, apr_col in _XLSM_TO_APR_PHASE:
        mapped[apr_col] = a2_row.get(xlsm_key, "")
    # Phase dates, as the CSV writes them (YYYY-MM-DD). A blank or unparseable workbook date is not
    # mapped at all, so it can never blank a date the row already has.
    for xlsm_key, apr_col in XLSM_TO_APR_DATE:
        date_text = _normalize_phase_date(a2_row.get(xlsm_key, ""))
        if date_text is not None:
            mapped[apr_col] = date_text
    # Income-tier unit counts, per development stage. HCD codes the stage as the field
    # number (A2_4 entitlement, A2_7 building permit, A2_10 certificate of occupancy) and
    # the deed restriction as a Deed/None suffix. Unlike the identity fields above these
    # ARE patterned, so they are generated rather than tabulated. Omitting them left every
    # XLSM-upserted row with unit totals but no affordability breakdown.
    # The 2025 form added aLow and eLow tiers and A2_26_Hist. A workbook of an earlier form has no such
    # header, and a field with no header in the source is not written (ruled 2026-11-20): an update never
    # blanks a value the row already holds.
    for a2_stage, prefix in zip(("A2_4", "A2_7", "A2_10"), STAGE_PREFIXES):
        for a2_tier, tier in A2_TIER_CODES:
            for suffix, part in (("Deed", "DR"), ("None", "NDR")):
                key = f"{a2_stage}_{a2_tier}{suffix}"
                if a2_tier in _TIERS_NEW_IN_2025 and key not in a2_row:
                    continue
                mapped[f"{prefix}{tier}_INCOME_{part}"] = a2_row.get(key, "")
        mapped[f"{prefix}ABOVE_MOD_INCOME"] = a2_row.get(f"{a2_stage}_Above", "")
    if "A2_26_Hist" in a2_row:
        mapped["HISTORIC_SITES"] = a2_row["A2_26_Hist"]
    mapped["JURIS_NAME"] = identity_row.get("JURIS_NAME", "")
    mapped["CNTY_NAME"] = identity_row.get("CNTY_NAME", "")
    mapped["YEAR"] = identity_row.get("YEAR", "")
    return mapped


# ---------------------------------------------------------------------------
# Record stage: csv records -> repaired records -> DataFrame
# ---------------------------------------------------------------------------

# The repairs below were calibrated on the 52-column export; at any other width they do not run.
LEGACY_LAYOUT_WIDTH = 52
# A record starts where the county is a California county and YEAR is four digits. Which years are kept is
# decided later, by the validity filter alone (`valid_years`); the start test must not depend on it.
YEAR_SHAPE = re.compile(r"[0-9]{4}")
CA_COUNTIES = frozenset((
    "Alameda", "Alpine", "Amador", "Butte", "Calaveras", "Colusa", "Contra Costa", "Del Norte",
    "El Dorado", "Fresno", "Glenn", "Humboldt", "Imperial", "Inyo", "Kern", "Kings", "Lake", "Lassen",
    "Los Angeles", "Madera", "Marin", "Mariposa", "Mendocino", "Merced", "Modoc", "Mono", "Monterey",
    "Napa", "Nevada", "Orange", "Placer", "Plumas", "Riverside", "Sacramento", "San Benito",
    "San Bernardino", "San Diego", "San Francisco", "San Joaquin", "San Luis Obispo", "San Mateo",
    "Santa Barbara", "Santa Clara", "Santa Cruz", "Shasta", "Sierra", "Siskiyou", "Solano", "Sonoma",
    "Stanislaus", "Sutter", "Tehama", "Trinity", "Tulare", "Tuolumne", "Ventura", "Yolo", "Yuba",
))
NULL_TOKEN = "NULL"


def _unit_cat_values():
    """The UNIT_CAT list rule of template_spec.json (the workbook's own vocabulary)."""
    spec = json.loads((_THIS_DIR / "template_spec.json").read_text(encoding="utf-8"))
    (rule,) = [r for r in spec["rules"] if r["apr_column"] == "UNIT_CAT" and r["type"] == "list"]
    return frozenset(rule["formula1"].strip('"').split(","))


# template_validator is not imported: it imports this module.
UNIT_CAT_VALUES = _unit_cat_values()
TENURE_VALUES = frozenset(FORM_TO_CSV_TENURE.values())
OPENER_QUOTE_EVIDENCE_COLS = ("NO_FA_DR",)
SONOMA_MEMO_PREFIX = "Applied ABAG methodology from Technical Memo"
SONOMA_MEMO_SPLIT_TAIL = ("30% Low", "30% Mod", '10% AM."')
SONOMA_MEMO_TARGET_COLS = (
    "TERM_AFF_DR", "DEM_DES_UNITS", "DEM_OR_DES_UNITS", "DEM_DES_UNITS_OWN_RENT",
    "DENSITY_BONUS_TOTAL", "DENSITY_BONUS_NUMBER_OTHER_INCENTIVES",
)
_SONOMA_MEMO_SOURCE_COLS = (
    "DEM_DES_UNITS_OWN_RENT", "DENSITY_BONUS_TOTAL", "DENSITY_BONUS_NUMBER_OTHER_INCENTIVES",
    "DENSITY_BONUS_INCENTIVES", "DENSITY_BONUS_RECEIVE_REDUCTION", "NOTES",
)
SONOMA_MEMO_LOST_COLS = ("DENSITY_BONUS_INCENTIVES", "DENSITY_BONUS_RECEIVE_REDUCTION", "NOTES")
SPLIT_MAX_SPAN = 8
FOLD_MAX_LEAD = 9
SPLIT_PARENT_MAX_TRAILING_NULL = 40  # start rows with >= 40 trailing NULLs are split parents
_BACKSLASH_QUOTE = chr(92) * 2 + chr(34)
_BACKSLASH_QUOTE_COMMA = _BACKSLASH_QUOTE + ","
_WHOLE_NUMBER = re.compile(r"-?\d+")
_RECORD_COUNTS = (
    "opener_quote_cells_kept", "opener_quote_cells_emptied", "overwide_rows_trimmed",
    "overwide_rows_unrepaired", "split_records_rejoined", "split_continuation_rows",
    "notes_continuation_rows", "notes_continuation_parents", "fold_terminator_quotes_stripped",
    "continuation_rows_unresolved", "sonoma_memo_rows_realigned", "shifted_rows_realigned_merge",
    "shifted_rows_realigned_merge_next", "shifted_rows_realigned_unmerge", "shifted_rows_unresolved",
    "shifted_rows_realigned_merge_text", "text_split_rows_unresolved",
)


def _layout_count_cols(header):
    """Every stage's income-tier columns and stage total, in header order (() if there are none)."""
    if "VLOW_INCOME_DR" not in header or "NO_OTHER_FORMS_OF_READINESS" not in header:
        return ()
    wanted = {c for cols in stage_tier_cols(header).values() for c in cols} | set(PHASE_APR_COLS)
    return tuple(c for c in header if c in wanted)


def _whole_number_cols(header):
    cols = ("YEAR", *_layout_count_cols(header), "EXTR_LOW_INCOME_UNITS", "DEM_DES_UNITS",
            "DENSITY_BONUS_TOTAL", "DENSITY_BONUS_NUMBER_OTHER_INCENTIVES")
    return tuple(c for c in cols if c in header)


# A list while `--debug-records` is on: (repair kind, record) for every record a step lists. The records
# are written when the load ends, so each shows its final fields.
_debug_records = None


def _write_debug_records(path, records):
    """One JSON line per repaired record: its repair kind, first source line and final fields."""
    with open(path, "w", encoding="utf-8") as fh:
        for repair, rec in records:
            fh.write(json.dumps({"repair": repair, "start": rec["start"], "fields": rec["fields"]}) + "\n")


class _RecordStage:
    """Shared state of one `_load_repaired_records` run: the header, counters, diagnostics."""

    def __init__(self, header):
        self.header = header
        self.width = len(header)
        self.ix = {c: i for i, c in enumerate(header)}
        self.counts = dict.fromkeys(_RECORD_COUNTS, 0)
        self.rejects = []
        self.reconstructed = []
        self.layout_count_ixs = [self.ix[c] for c in _layout_count_cols(header)]
        self.date_ixs = [self.ix[c] for c in DATE_COLS if c in self.ix]
        self.has_layout = (bool(self.layout_count_ixs) and len(self.date_ixs) == len(DATE_COLS)
                           and "UNIT_CAT" in self.ix and "TENURE" in self.ix)

    def has(self, *cols):
        return all(c in self.ix for c in cols)

    def value(self, fields, col):
        i = self.ix.get(col)
        return fields[i] if i is not None and i < len(fields) else ""

    def lead(self, fields):
        """Width minus the trailing run of NULL cells."""
        return self.width - _trailing_null_run(fields)

    def is_start(self, fields):
        return (len(fields) == self.width
                and fields[self.ix["CNTY_NAME"]] in CA_COUNTIES
                and YEAR_SHAPE.fullmatch(fields[self.ix["YEAR"]].strip()) is not None)

    def note(self, rec, repair, before, lost=()):
        """List a repaired record: `columns_rebuilt` is every column whose cell differs between
        `before` (the field list before the repair step) and the record now; NULL counts as blank."""
        fields = rec["fields"]
        if _debug_records is not None:
            _debug_records.append((repair, rec))
        blank = lambda v: "" if v == NULL_TOKEN else v
        rebuilt = [h for h, b, a in zip(self.header, before, fields) if blank(b) != blank(a)]
        self.reconstructed.append({
            "source_line": rec["start"], "JURIS_NAME": self.value(fields, "JURIS_NAME"),
            "YEAR": self.value(fields, "YEAR"), "JURS_TRACKING_ID": self.value(fields, "JURS_TRACKING_ID"),
            "repair": repair, "columns_rebuilt": "|".join(rebuilt), "columns_lost": "|".join(lost),
        })

    def layout_valid(self, fields):
        """UNIT_CAT/TENURE in their vocabularies, dates dates, counts integers."""
        if len(fields) != self.width:
            return False
        if fields[self.ix["UNIT_CAT"]] not in UNIT_CAT_VALUES or fields[self.ix["TENURE"]] not in TENURE_VALUES:
            return False
        for i in self.date_ixs:
            v = fields[i]
            if v.strip() and _normalize_phase_date(v) is None:
                return False
        for i in self.layout_count_ixs:
            v = fields[i]
            if v.strip() and v != NULL_TOKEN and not _WHOLE_NUMBER.fullmatch(v):
                return False
        return True


def _trailing_null_run(fields):
    n = 0
    for v in reversed(fields):
        if v != NULL_TOKEN:
            break
        n += 1
    return n


def _opener_quote_step(records, stage, opener_lines):
    """A lone quote left by an opener is kept only where workbooks show it (`NO_FA_DR`)."""
    lines = sorted(opener_lines)
    for rec in records:
        k = bisect_left(lines, rec["start"])
        if k == len(lines) or lines[k] > rec["end"]:
            continue
        before, emptied = list(rec["fields"]), 0
        for i, v in enumerate(rec["fields"][:stage.width]):
            if v != '"':
                continue
            if stage.header[i] in OPENER_QUOTE_EVIDENCE_COLS:
                stage.counts["opener_quote_cells_kept"] += 1
                rec["opener_quote_kept"] = True
            else:
                rec["fields"][i] = ""
                emptied += 1
        if emptied:
            stage.counts["opener_quote_cells_emptied"] += emptied
            stage.note(rec, "opener_quote_emptied", before)


def _overwide_step(records, stage):
    """Excess all NULL: keep the first W fields (stripping a `\"\"\"` remnant); else reject."""
    kept = []
    for rec in records:
        fields = rec["fields"]
        if len(fields) <= stage.width:
            kept.append(rec)
            continue
        if all(v == NULL_TOKEN for v in fields[stage.width:]):
            trimmed = fields[:stage.width]
            for i, v in enumerate(trimmed):
                if v.endswith('"""'):
                    trimmed[i] = v[:-3]
            rec["fields"] = trimmed
            stage.counts["overwide_rows_trimmed"] += 1
            stage.note(rec, "overwide_trim", fields)
            kept.append(rec)
        else:
            stage.counts["overwide_rows_unrepaired"] += 1
            stage.rejects.append({"source_line": rec["start"], "width": len(fields),
                                  "fields": json.dumps(fields)})
    return kept


def _split_step(records, stage):
    """Rejoin a record split inside one field: parent with t >= 1 trailing NULLs + continuations."""
    out, i = [], 0
    while i < len(records):
        rec = records[i]
        fields = rec["fields"]
        t = _trailing_null_run(fields) if stage.is_start(fields) else 0
        if t >= 1:
            k = stage.width - t
            total, j = k, i + 1
            while (total < stage.width and j < len(records) and len(records[j]["fields"]) == stage.width
                   and not stage.is_start(records[j]["fields"])):
                total += stage.lead(records[j]["fields"]) - 1
                j += 1
            if total == stage.width and j > i + 1:
                merged = fields[:k]
                for cont in records[i + 1:j]:
                    cf = cont["fields"]
                    merged[-1] = merged[-1] + "\n" + cf[0]
                    merged.extend(cf[1:stage.lead(cf)])
                rec["fields"], rec["end"] = merged, records[j - 1]["end"]
                stage.counts["split_records_rejoined"] += 1
                stage.counts["split_continuation_rows"] += j - i - 1
                stage.note(rec, "split_rejoin", fields)
                out.append(rec)
                i = j
                continue
        out.append(rec)
        i += 1
    return out


def _fold_step(records, stage):
    """Fold NOTES continuations into the parent that immediately precedes them (adjacency guard)."""
    out, parent = [], None
    for rec in records:
        fields = rec["fields"]
        if (parent is not None and len(fields) == stage.width and not stage.is_start(fields)
                and stage.lead(fields) <= FOLD_MAX_LEAD):
            pieces = fields[:stage.lead(fields)]
            parent["notes_text"] = ",".join(pieces)
            before = list(parent["fields"])
            parent["fields"][stage.ix["NOTES"]] += "\n" + parent["notes_text"]
            if not parent.get("folded"):
                parent["folded"] = True
                stage.counts["notes_continuation_parents"] += 1
                stage.note(parent, "notes_fold", before)
            stage.counts["notes_continuation_rows"] += 1
            continue
        if parent is not None and parent.get("folded") and parent["notes_text"].endswith('"'):
            parent["fields"][stage.ix["NOTES"]] = parent["fields"][stage.ix["NOTES"]][:-1]
            stage.counts["fold_terminator_quotes_stripped"] += 1
        if len(fields) == stage.width and not stage.is_start(fields):
            stage.counts["continuation_rows_unresolved"] += 1
        parent = rec if stage.is_start(fields) and _trailing_null_run(fields) == 0 else None
        out.append(rec)
    if parent is not None and parent.get("folded") and parent["notes_text"].endswith('"'):
        parent["fields"][stage.ix["NOTES"]] = parent["fields"][stage.ix["NOTES"]][:-1]
        stage.counts["fold_terminator_quotes_stripped"] += 1
    return out


def _sonoma_memo_step(records, stage):
    """Sonoma's memo text contains bare commas, so it splits into four cells and shifts the rest left."""
    ix = stage.ix
    for rec in records:
        f = rec["fields"]
        if (len(f) != stage.width
                or not f[ix["NO_FA_DR"]].startswith(SONOMA_MEMO_PREFIX)
                or (f[ix["TERM_AFF_DR"]], f[ix["DEM_DES_UNITS"]], f[ix["DEM_OR_DES_UNITS"]])
                != SONOMA_MEMO_SPLIT_TAIL):
            continue
        before = list(f)
        old = {c: f[ix[c]] for c in _SONOMA_MEMO_SOURCE_COLS}
        f[ix["NO_FA_DR"]] = ",".join([f[ix["NO_FA_DR"]], f[ix["TERM_AFF_DR"]], f[ix["DEM_DES_UNITS"]],
                                      f[ix["DEM_OR_DES_UNITS"]][:-1]])
        for target, source in zip(SONOMA_MEMO_TARGET_COLS, _SONOMA_MEMO_SOURCE_COLS):
            f[ix[target]] = old[source]
        for c in SONOMA_MEMO_LOST_COLS:
            f[ix[c]] = ""
        stage.counts["sonoma_memo_rows_realigned"] += 1
        stage.note(rec, "sonoma_memo", before, SONOMA_MEMO_LOST_COLS)


def _shift_candidates(fields, stage):
    """Every merge / merge_next / unmerge realignment of one row: (kind, new_fields, lost)."""
    width, header = stage.width, stage.header
    out = []
    for i in range(3, width):
        if chr(92) not in fields[i]:
            continue
        for j in range(i + 1, min(i + SPLIT_MAX_SPAN, width - 1) + 1):
            if not fields[j].endswith('"') or _BACKSLASH_QUOTE not in ",".join(fields[i:j + 1]):
                continue
            body = fields[j][:-1]
            merged = ",".join(fields[i:j] + [body])
            out.append(("merge", fields[:i] + [merged] + fields[j + 1:] + [""] * (j - i),
                        header[width - (j - i):]))
            if "," in body:
                a, _, b = body.rpartition(",")
                merged = ",".join(fields[i:j] + ([a] if a else []))
                lost = header[width - (j - i - 1):] if j - i - 1 else []
                out.append(("merge_next", fields[:i] + [merged, b] + fields[j + 1:] + [""] * (j - i - 1), lost))
    for i in range(width):
        v = fields[i]
        if _BACKSLASH_QUOTE_COMMA not in v or not v.endswith('"'):
            continue
        body = v[:-1]
        cut = body.find(_BACKSLASH_QUOTE_COMMA)
        new = fields[:i] + [body[:cut], body[cut + len(_BACKSLASH_QUOTE_COMMA):]] + fields[i + 1:]
        if len(new) == width + 1 and new[-1] == NULL_TOKEN:
            new = new[:-1]
        if len(new) == width:
            out.append(("unmerge", new, []))
    return out


_TERM_NUMBER = re.compile(r"[\d,]*")


def _blank_or_token(value, pattern):
    """`value` fully matches `pattern`, or is the NULL marker or a missing-information token."""
    return (not value.strip() or pattern.fullmatch(value) is not None or value == NULL_TOKEN
            or _is_missing_token(value))


def _text_split_step(rec, stage):
    """A note split at a comma: `NO_FA_DR` and `TERM_AFF_DR` hold two pieces of one text.

    Evidence (siblings of the same jurisdiction-year, e.g. NAPA COUNTY, DANVILLE): `TERM_AFF_DR` is
    blank, a number or N/A, and `DEM_DES_UNITS` a whole number, never a text fragment. A row whose
    `TERM_AFF_DR` holds text is realigned only when joining the two cells with a bare comma (the
    second ends in the stray closing quote, which is dropped) leaves a plausible `TERM_AFF_DR` and
    `DEM_DES_UNITS`; the last column is then lost. Any other row is left and counted.
    """
    f, ix = rec["fields"], stage.ix
    text, term = ix["NO_FA_DR"], ix["TERM_AFF_DR"]
    if _blank_or_token(f[term], _TERM_NUMBER):
        return
    new = f[:text] + [f[text] + "," + f[term][:-1]] + f[term + 1:] + [""]
    if (f[term].endswith('"') and f[text]
            and _blank_or_token(new[term], _TERM_NUMBER)
            and _blank_or_token(new[ix["DEM_DES_UNITS"]], _WHOLE_NUMBER)):
        rec["fields"] = new
        stage.counts["shifted_rows_realigned_merge_text"] += 1
        stage.note(rec, "shifted_merge_text", f, stage.header[-1:])
    else:
        stage.counts["text_split_rows_unresolved"] += 1


def _shifted_row_step(records, stage):
    """A start row whose layout is invalid is realigned only when exactly one candidate is valid."""
    if not stage.has_layout:
        return
    for rec in records:
        fields = rec["fields"]
        if not stage.is_start(fields) or _trailing_null_run(fields) >= SPLIT_PARENT_MAX_TRAILING_NULL:
            continue
        if stage.layout_valid(fields):
            _text_split_step(rec, stage)
            continue
        valid = {}
        for kind, new, lost in _shift_candidates(fields, stage):
            if len(new) == stage.width and stage.layout_valid(new):
                valid.setdefault(tuple(new), (kind, lost))
        if len(valid) != 1:
            stage.counts["shifted_rows_unresolved"] += 1
            continue
        ((new, (kind, lost)),) = valid.items()
        rec["fields"] = list(new)
        stage.counts[f"shifted_rows_realigned_{kind}"] += 1
        stage.note(rec, f"shifted_{kind}", fields, lost)


_CANONICAL_INTEGER = r"0|-?[1-9][0-9]*"
_READ_CHUNK_ROWS = 100_000


def _to_int64_columns(df, header):
    """YEAR and other whole-number columns that round-trip become Int64.

    A column round-trips when every present cell is the canonical text of an int64-sized integer
    (no sign other than a leading minus, no leading zeros, at most 18 characters): the same cells
    for which `str(int(cell)) == cell`, tested on the text with one anchored match.
    """
    for col in _whole_number_cols(header):
        cells = df[col].array
        if cells._str_fullmatch(_CANONICAL_INTEGER).all() and (cells._str_len() <= 18).all():
            df[col] = pd.Series(pd.arrays.ArrowExtensionArray(pc.cast(cells._pa_array, pa.int64()))).astype("Int64")


def _is_valid_utf8(path):
    """True when every byte of the file at `path` decodes as UTF-8 (pyarrow rejects invalid bytes; pandas replaces them)."""
    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        with open(path, "rb") as fh:
            while block := fh.read(1 << 24):
                decoder.decode(block)
        decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        return False
    return True


def _read_text_frame_pandas(path):
    """The CSV at `path` as an all-text frame of pyarrow strings, read in chunks by pandas.

    A blank cell and the `NULL` marker stay text and a short row is NA-padded. The file holds no
    record wider than the header (pass A removed them). `index_col=False` keeps pandas from reading a
    first wide record's extra field as an index; a leftover wide row is truncated with a ParserWarning,
    not rejected. Invalid UTF-8 is replaced.
    """
    chunks = pd.read_csv(path, dtype="string[pyarrow]", keep_default_na=False, na_values=[],
                         index_col=False, encoding="utf-8", encoding_errors="replace",
                         chunksize=_READ_CHUNK_ROWS)
    return pd.concat(chunks, ignore_index=True)


def _read_text_frame(path):
    """The CSV at `path` as an all-text frame of pyarrow strings.

    pyarrow reads every column as text (no null values, so a blank cell and the `NULL` marker stay text)
    and the table becomes a frame with `string[pyarrow]` columns, with no Python object per cell. A wider
    row is an error. pyarrow cannot pad a short row or replace invalid UTF-8, so a file with either goes
    through `_read_text_frame_pandas`, which does both.
    """
    if not _is_valid_utf8(path):
        return _read_text_frame_pandas(path)
    short_rows = []

    def on_invalid_row(row):
        if row.actual_columns < row.expected_columns:
            short_rows.append(row.number)
            return "skip"
        return "error"

    # utf-8-sig drops a BOM and csv.reader on the open file keeps a quoted newline in a header name,
    # so the names match the ones pyarrow reads.
    with open(path, encoding="utf-8-sig", newline="") as fh:
        names = next(csv.reader(fh))
    table = pacsv.read_csv(
        path,
        read_options=pacsv.ReadOptions(),
        parse_options=pacsv.ParseOptions(newlines_in_values=True, invalid_row_handler=on_invalid_row),
        convert_options=pacsv.ConvertOptions(column_types={name: pa.string() for name in names},
                                             strings_can_be_null=False, null_values=[]))
    if short_rows:
        return _read_text_frame_pandas(path)
    return table.to_pandas(types_mapper=lambda _: pd.StringDtype("pyarrow"), self_destruct=True)


def _translated_copy(path, out_path):
    """Stream the file at `path` to `out_path` with universal newlines (CRLF and a bare CR become a newline)."""
    with open(path, encoding="utf-8", errors="replace") as src, \
            open(out_path, "w", encoding="utf-8", newline="") as dst:
        shutil.copyfileobj(src, dst)
    return out_path


def _copy_without_records(path, spans, out_path):
    """Stream the file at `path` to `out_path`, leaving out the physical lines of each (first, last) span."""
    spans = sorted(spans)
    k = 0
    with open(path, encoding="utf-8", errors="replace", newline="") as src, \
            open(out_path, "w", encoding="utf-8", newline="") as dst:
        for number, line in enumerate(src, 1):
            while k < len(spans) and spans[k][1] < number:
                k += 1
            if k < len(spans) and spans[k][0] <= number:
                continue
            dst.write(line)
    return out_path


def _flag_by_unique(series, predicate):
    """Boolean array: `predicate(cell)` for every cell, evaluated once per distinct text; NA is False."""
    codes, uniques = pd.factorize(series)
    verdict = np.fromiter((predicate(u) for u in uniques), dtype=bool, count=len(uniques))
    flags = np.zeros(len(series), dtype=bool)
    present = codes >= 0
    flags[present] = verdict[codes[present]]
    return flags


def _as_bool(result):
    """A boolean array from a pandas boolean result, NA read as False."""
    return np.asarray(pd.Series(result).fillna(False), dtype=bool)


def _candidate_mask(df, stage, widths, starts, ends, opener_lines):
    """Frame rows some record step could act on; every other row is a width-W start row that no step
    touches and that resets every step's state.

    A row is a candidate when: its start test fails; its last cell is NULL (split parent); it overlaps an
    opener line; it has the Sonoma memo shape; it is a start row whose layout is invalid; or it is a
    layout-valid start row whose TERM_AFF_DR is neither blank, a number, NULL nor a missing token.
    """
    n = len(df)
    if not stage.has("CNTY_NAME", "YEAR"):
        return np.ones(n, dtype=bool)
    ix, header = stage.ix, stage.header
    full = widths == stage.width
    start = (full & _as_bool(df["CNTY_NAME"].isin(CA_COUNTIES))
             & _flag_by_unique(df["YEAR"], lambda v: YEAR_SHAPE.fullmatch(v.strip()) is not None))
    cand = ~start
    cand |= start & _as_bool(df[header[-1]] == NULL_TOKEN)
    opener = np.fromiter(sorted(opener_lines), dtype=np.int64)
    if len(opener):
        k = np.searchsorted(opener, starts, side="left")
        cand |= (k < len(opener)) & (opener[np.minimum(k, len(opener) - 1)] <= ends)
    if stage.has(*SONOMA_MEMO_TARGET_COLS, "NO_FA_DR", *SONOMA_MEMO_LOST_COLS):
        memo = full & _as_bool(df["NO_FA_DR"].str.startswith(SONOMA_MEMO_PREFIX))
        for col, tail in zip(("TERM_AFF_DR", "DEM_DES_UNITS", "DEM_OR_DES_UNITS"), SONOMA_MEMO_SPLIT_TAIL):
            memo &= _as_bool(df[col] == tail)
        cand |= memo
    if stage.has_layout:
        valid = (_flag_by_unique(df["UNIT_CAT"], UNIT_CAT_VALUES.__contains__)
                 & _flag_by_unique(df["TENURE"], TENURE_VALUES.__contains__))
        blank_or = lambda ok: (lambda v: not v.strip() or ok(v))
        for i in stage.date_ixs:
            valid &= _flag_by_unique(df[header[i]], blank_or(lambda v: _normalize_phase_date(v) is not None))
        for i in stage.layout_count_ixs:
            valid &= _flag_by_unique(
                df[header[i]], blank_or(lambda v: v == NULL_TOKEN or _WHOLE_NUMBER.fullmatch(v) is not None))
        cand |= start & ~valid
        if stage.has("NO_FA_DR", "TERM_AFF_DR"):
            term_ok = _flag_by_unique(df["TERM_AFF_DR"], lambda v: _blank_or_token(v, _TERM_NUMBER))
            cand |= start & valid & ~term_ok
    return cand


def _segments(candidate):
    """[lo, hi) stream ranges: each maximal run of candidates plus the one non-candidate before it."""
    edges = np.diff(np.concatenate(([0], candidate.astype(np.int8), [0])))
    run_start, run_end = np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)
    return list(zip(np.maximum(run_start - 1, 0).tolist(), run_end.tolist()))


def _load_repaired_records(path, opener_lines):
    """Load the CSV at `path` as a DataFrame, repairing the records the record steps can act on.

    Returns (df, overwide_rejects, reconstructed, counts); `df.attrs` carries `opener_quote_kept_rows`
    (frame positions after the splice) and `rows_parsed_after_fix`. Pass A (`_record_map`) lists every
    record; records wider than the header are cut out of the file pandas reads, so it never sees one.
    The rest is read once as an all-text columnar frame. Only the runs of candidate records (and the one
    record before each run) become field lists; the six steps run on them, step by step across all runs,
    in this order: opener quotes, over-wide rows, split records, NOTES folds, the Sonoma memo, shifted
    rows. The repaired records replace their rows in one splice, then blank and `NULL` cells become NA.
    """
    with open(path, encoding="utf-8", errors="replace", newline="") as fh:
        header = next(csv.reader(fh))
    stage = _RecordStage(header)
    width = stage.width
    with tempfile.TemporaryDirectory() as scratch:
        starts, ends, widths, overwide, cr_records = _record_map(path, width)
        if cr_records:  # today's text had every CR translated to a newline, inside quoted fields too
            path = _translated_copy(path, Path(scratch) / "translated.csv")
            starts, ends, widths, overwide, _ = _record_map(path, width)
        read_path = path
        if overwide:  # over-wide records never reach pandas; their trimmed or rejected forms re-enter below
            wide = np.flatnonzero(widths > width)
            read_path = _copy_without_records(path, zip(starts[wide].tolist(), ends[wide].tolist()),
                                              Path(scratch) / "narrow.csv")
        df = _read_text_frame(read_path)
    in_frame = widths <= width
    if len(df) != int(in_frame.sum()):
        raise AssertionError(f"frame rows {len(df)} != pass A records of width <= {width}: {int(in_frame.sum())}")
    frame_stream = np.flatnonzero(in_frame)            # stream index of each frame row
    stream_frame = np.full(len(widths), -1, dtype=np.int64)
    stream_frame[frame_stream] = np.arange(len(frame_stream))

    candidate = np.zeros(len(widths), dtype=bool)
    candidate[~in_frame] = True
    candidate[frame_stream] = _candidate_mask(df, stage, widths[in_frame], starts[in_frame], ends[in_frame],
                                              opener_lines)
    spans = _segments(candidate)

    overwide_fields = dict(overwide)
    wanted = np.concatenate([np.arange(lo, hi) for lo, hi in spans]) if spans else np.empty(0, dtype=np.int64)
    wanted_frame = stream_frame[wanted][stream_frame[wanted] >= 0]
    cells = dict(zip(wanted_frame.tolist(), df.iloc[wanted_frame].to_numpy(dtype=object).tolist()))
    segments = []
    for lo, hi in spans:
        seg = []
        for i in range(lo, hi):
            fields = (overwide_fields[int(starts[i])] if widths[i] > width
                      else cells[int(stream_frame[i])][:int(widths[i])])
            seg.append({"start": int(starts[i]), "end": int(ends[i]), "fields": fields, "src": i})
        segments.append(seg)
    del cells, overwide_fields, overwide

    for seg in segments:
        _opener_quote_step(seg, stage, opener_lines)
    segments = [_overwide_step(seg, stage) for seg in segments]
    if width != LEGACY_LAYOUT_WIDTH:
        # The split, fold, memo and shifted-row steps use thresholds calibrated on the 52-column export.
        # Their candidates are left as read, and counted.
        stage.counts["legacy_repair_triggers_skipped"] = int(candidate[frame_stream].sum())
    elif stage.has("CNTY_NAME", "YEAR"):
        segments = [_split_step(seg, stage) for seg in segments]
        if stage.has("NOTES"):
            segments = [_fold_step(seg, stage) for seg in segments]
        if stage.has(*SONOMA_MEMO_TARGET_COLS, "NO_FA_DR", *SONOMA_MEMO_LOST_COLS):
            for seg in segments:
                _sonoma_memo_step(seg, stage)
        for seg in segments:
            _shifted_row_step(seg, stage)

    df, kept_positions = _splice(df, spans, segments, frame_stream, stream_frame, header,
                                 {record["source_line"] for record in stage.reconstructed})
    # Only a blank cell and the export's NULL marker are missing. Default NA parsing would blank
    # a literal "N/A", "n/a", "NA", "None" or "null" that the source file actually holds.
    for col in df.columns:
        df[col] = df[col].mask(df[col].isin(["", NULL_TOKEN]))
    _to_int64_columns(df, header)
    df.attrs["opener_quote_kept_rows"] = kept_positions
    df.attrs["rows_parsed_after_fix"] = int((widths == width).sum())
    return df, stage.rejects, stage.reconstructed, stage.counts


def _splice(df, spans, segments, frame_stream, stream_frame, header, repair_lines):
    """Replace the frame rows of every span by its repaired records, in stream order.

    Returns (frame, positions): the new frame, with a fresh RangeIndex, and the positions in it of
    the repaired records flagged `opener_quote_kept`. The columns of `df` are consumed (deleted as
    each is spliced); the caller replaces its frame with the result.
    """
    if not spans:
        return df, []
    width = len(header)
    replaced = np.zeros(len(df), dtype=bool)
    for lo, hi in spans:
        rows = stream_frame[lo:hi]
        replaced[rows[rows >= 0]] = True
    flat = [rec for seg in segments for rec in seg]
    new_rows = pd.DataFrame([rec["fields"] + [None] * (width - len(rec["fields"])) for rec in flat],
                            columns=header).astype("string[pyarrow]")
    keep = np.flatnonzero(~replaced)
    keys = np.concatenate([frame_stream[keep], np.fromiter((rec["src"] for rec in flat), dtype=np.int64,
                                                           count=len(flat))])
    order = np.argsort(keys, kind="stable")
    take = np.concatenate([keep, len(df) + np.arange(len(flat))])[order]
    # One column at a time, releasing each source column once its spliced copy exists, so the peak
    # is the frame plus one column rather than three frames.
    spliced = {}
    for col in list(df.columns):
        spliced[col] = pd.concat([df[col], new_rows[col]], ignore_index=True).iloc[take].reset_index(drop=True)
        del df[col]
    out = pd.DataFrame(spliced)
    rank = np.empty(len(order), dtype=np.int64)
    rank[order] = np.arange(len(order))
    positions = [int(rank[len(keep) + j]) for j, rec in enumerate(flat) if rec.get("opener_quote_kept")]
    out.attrs["repair_sources"] = {rec["start"]: int(rank[len(keep) + j]) + 1
                                   for j, rec in enumerate(flat) if rec["start"] in repair_lines}
    return out, positions


# A truncated line carries UNIT_CAT and TENURE (fields 9-10), which separate permits that share
# an id, APN and address.
TRUNCATED_LINE_KEY_COLS = [*IDENTITY_KEY_COLS, "UNIT_CAT", "TENURE"]


def _dedupe_truncated_identities(truncated_rows):
    if truncated_rows.empty:
        return pd.DataFrame()
    """One row per identity, in file order, holding the source line's own values.

    Identities are compared after `_norm_key`, but the values returned are never normalized: they
    are what an append writes into the identity columns.
    """
    kept = truncated_rows.copy()
    for col in TRUNCATED_LINE_KEY_COLS:
        if col not in kept.columns:
            kept[col] = ""
    normalized = pd.DataFrame({col: kept[col].map(lambda v, col=col: _norm_key(col, v))
                               for col in TRUNCATED_LINE_KEY_COLS})
    return kept[~normalized.duplicated(keep="first")].copy()


def _identity_key(row):
    return tuple(_norm_key(col, row.get(col, "")) for col in TRUNCATED_LINE_KEY_COLS)


def _build_identity_source_map(truncated_rows):
    if truncated_rows.empty:
        return {}
    source_map = {}
    for _, row in truncated_rows.iterrows():
        key = _identity_key(row)
        entry = source_map.setdefault(key, {"source_lines": [], "raw_row_count": 0})
        entry["raw_row_count"] += 1
        source_line = row.get("_source_line")
        if pd.isna(source_line):
            continue
        line_int = int(source_line)
        if line_int not in entry["source_lines"]:
            entry["source_lines"].append(line_int)
    for entry in source_map.values():
        entry["source_lines"].sort()
    return source_map


def _identity_context(identity, source_info, workbook_path):
    return {
        "workbook_path": Path(workbook_path).name,
        "source_lines": "|".join(str(v) for v in source_info["source_lines"]),
        "raw_truncated_rows_for_identity": source_info["raw_row_count"],
        "JURIS_NAME": identity.get("JURIS_NAME", ""),
        "CNTY_NAME": identity.get("CNTY_NAME", ""),
        "YEAR": identity.get("YEAR", ""),
        "APN": identity.get("APN", ""),
        "STREET_ADDRESS": identity.get("STREET_ADDRESS", ""),
        "JURS_TRACKING_ID": identity.get("JURS_TRACKING_ID", ""),
        "PROJECT_NAME": identity.get("PROJECT_NAME", ""),
        "UNIT_CAT": identity.get("UNIT_CAT", ""),
        "TENURE": identity.get("TENURE", ""),
    }


def _candidate_excel_row_numbers(candidates):
    row_numbers = []
    for candidate in candidates:
        raw = candidate.get("__excel_row_number")
        try:
            row_numbers.append(int(raw))
        except (TypeError, ValueError):
            row_numbers.append("")
    return row_numbers


def _candidate_key_digest(candidates):
    fields = ["A2_1_ID", "A2_1_Current", "A2_1_Address", "A2_2_Unit", "A2_3_Tenure"]
    parts = []
    for candidate in candidates:
        values = [_norm_str(candidate.get(field, "")) for field in fields]
        parts.append(",".join(values))
    return " ; ".join(parts)


def _build_ambiguity_record(
    stage,
    xlsm_count,
    df_count,
    identity,
    source_info,
    workbook_path,
    match_stage_used="",
    excel_row_numbers=None,
    candidate_key_digest="",
    integrity_issue=None,
):
    if excel_row_numbers is None:
        excel_row_numbers = []
    record = _identity_context(identity, source_info, workbook_path)
    record.update(
        {
            "ambiguity_stage": stage,
            "xlsm_candidate_count": xlsm_count,
            "df_candidate_count": df_count,
            "match_stage_used": match_stage_used,
            "excel_row_numbers": "|".join(str(v) for v in excel_row_numbers if str(v)),
            "candidate_key_digest": candidate_key_digest,
            "integrity_violation_reason": "",
            "integrity_expected_tracking_id": "",
            "integrity_candidate_tracking_ids": "",
        }
    )
    if integrity_issue:
        record.update(integrity_issue)
    return record


def _tracking_stage_integrity_issue(match_result, identity):
    if match_result["match_stage_used"] != "tracking_id":
        return None
    expected_id = _norm_str(identity.get("JURS_TRACKING_ID", ""))
    observed = [_norm_str(candidate.get("A2_1_ID", "")) for candidate in match_result["candidates"]]
    bad_ids = [candidate_id for candidate_id in observed if candidate_id != expected_id]
    if not bad_ids:
        return None
    return {
        "integrity_violation_reason": "tracking_stage_candidate_id_mismatch",
        "integrity_expected_tracking_id": expected_id,
        "integrity_candidate_tracking_ids": "|".join(observed),
    }


def _normalize_mapped_payload(mapped):
    return {key: _norm_str(value) for key, value in mapped.items()}


def _all_mapped_payloads_equivalent(mapped_payloads):
    if not mapped_payloads:
        return False
    baseline = _normalize_mapped_payload(mapped_payloads[0])
    for payload in mapped_payloads[1:]:
        if _normalize_mapped_payload(payload) != baseline:
            return False
    return True


def _deterministic_candidate_index(excel_row_numbers):
    best_idx = 0
    best_row = None
    for idx, row_num in enumerate(excel_row_numbers):
        if isinstance(row_num, int) and (best_row is None or row_num < best_row):
            best_row = row_num
            best_idx = idx
    return best_idx


def _find_a2_matches(indexes, identity):
    track_id = _norm_id(identity.get("JURS_TRACKING_ID", ""))
    apn = _norm_id(identity.get("APN", ""))
    addr = _norm_str(identity.get("STREET_ADDRESS", ""))
    if track_id:
        hit = indexes["id_map"].get(track_id, [])
        if hit:
            return {
                "match_stage_used": "tracking_id",
                "candidates": hit,
                "excel_row_numbers": _candidate_excel_row_numbers(hit),
            }
    pair_hit = indexes["pair_map"].get((apn, addr), [])
    if pair_hit:
        return {
            "match_stage_used": "apn_address_pair",
            "candidates": pair_hit,
            "excel_row_numbers": _candidate_excel_row_numbers(pair_hit),
        }
    apn_hit = indexes["apn_map"].get(apn, [])
    return {
        "match_stage_used": "apn_only",
        "candidates": apn_hit,
        "excel_row_numbers": _candidate_excel_row_numbers(apn_hit),
    }


def _build_identity_index(df):
    """Map each normalized truncated-line key to the index labels of the rows holding it.

    `df` has a RangeIndex here (labels equal positions). Each key column is normalized once per distinct
    value, then the rows are grouped on the normalized columns.
    """
    if not len(df):
        return {}
    columns = {}
    for col in TRUNCATED_LINE_KEY_COLS:
        if col in df.columns:
            codes, uniques = pd.factorize(df[col])
            normalized = np.array([*(_norm_key(col, u) for u in uniques), _norm_key(col, pd.NA)], dtype=object)
            columns[col] = normalized[codes]           # code -1 (missing) selects the last entry
        else:
            columns[col] = np.full(len(df), "", dtype=object)
    return pd.DataFrame(columns).groupby(TRUNCATED_LINE_KEY_COLS, sort=False).indices


def _identity_matches(identity_index, identity):
    return identity_index.get(_identity_key(identity), np.empty(0, dtype=np.int64)).tolist()


def _narrow_by_line_fields(candidates, identity):
    """Keep the workbook rows that agree with the truncated line on APN, address, unit and tenure.

    Only non-empty line values filter. An empty result keeps all candidates.
    """
    checks = (("APN", lambda c: c.get("A2_1_Current", "")),
              ("STREET_ADDRESS", lambda c: c.get("A2_1_Address", "")),
              ("UNIT_CAT", lambda c: c.get("A2_2_Unit", "")),
              ("TENURE", lambda c: FORM_TO_CSV_TENURE.get(c.get("A2_3_Tenure", ""), c.get("A2_3_Tenure", ""))))
    wanted = [(_norm_key(col, identity.get(col, "")), field) for col, field in checks]
    narrowed = [c for c in candidates
                if all(not want or _norm_key(col, field(c)) == want for (want, field), (col, _) in zip(wanted, checks))]
    return narrowed or candidates


_ASCII_DECIMAL = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?", re.ASCII)


def _int64_value(val):
    """The `Int64` form of a mapped value: NA for blank, an int for an integral ASCII decimal in the
    int64 range, else None.

    None means the text stays as written and the column degrades: a literal token (N/A, None, nan,
    NULL ...), "1_000", non-ASCII digits and a count outside int64 are never `Int64` values here,
    whatever `Decimal` accepts.
    """
    text = "" if pd.isna(val) else str(val).strip()
    if not text:
        return pd.NA
    if _ASCII_DECIMAL.fullmatch(text) is None:
        return None
    number = Decimal(text)
    if not _is_finite_integral(number):
        return None
    return int(number) if -2**63 <= number < 2**63 else None


def _apply_mapped_to_df_row(df, idx, mapped):
    """Write mapped payload values into a single DataFrame row.

    Mapped values are workbook strings. Assigning one into a numeric column used to let
    pandas upcast the column implicitly, which is deprecated and will raise in a future
    pandas. Cast the column to object first: same resulting values, no warning.
    An `Int64` column keeps its dtype: a blank becomes NA and an integral in-range value an int
    (`_int64_value`); any other value, literal "nan", "None" or "N/A" included, is written as text
    and casts that column to object (counted as `int64_columns_degraded`).
    """
    for col, val in mapped.items():
        if col not in df.columns:
            continue
        if df[col].dtype == "Int64":
            converted = _int64_value(val)
            if converted is None:
                df[col] = df[col].astype(object)
            else:
                val = converted
        elif isinstance(val, str) and pd.api.types.is_numeric_dtype(df[col]):
            df[col] = df[col].astype(object)
        df.at[idx, col] = val


def _without_identity(mapped):
    """A mapped payload minus the identity columns: an update keeps the row's own identity values."""
    return {col: val for col, val in mapped.items() if col not in IDENTITY_KEY_COLS}


def _date_changes(df, idx, mapped, differences=None):
    """(filled, differing): mapped phase dates that land in a blank cell / replace a different date."""
    filled = differing = 0
    for stage, (_, col, _) in STAGES.items():
        if col not in mapped or col not in df.columns:
            continue
        existing = df.at[idx, col]
        if pd.isna(existing) or not str(existing).strip():
            filled += 1
        elif str(existing) != mapped[col]:
            differing += 1
            if differences is not None:
                differences.append({"source": int(idx) + 1, "stage": stage, "kind": "workbook_date_differs",
                                    "value_as_entered": _text_raw(existing),
                                    "interpreted_value": mapped[col],
                                    "reason": "Date recovered from the source workbook"})
    return filled, differing


def _count_date_changes(counters, df, pairs, identity, differences=None):
    for xlsm_row, idx in pairs:
        filled, differing = _date_changes(df, idx, map_a2_row_to_apr_record(xlsm_row, identity), differences)
        counters["upsert_dates_filled"] += filled
        counters["upsert_dates_differing"] += differing


def _apply_paired_upserts(pairs, df, identity):
    """Apply all paired XLSM-to-DF mappings, return count of rows updated."""
    for xlsm_row, idx in pairs:
        _apply_mapped_to_df_row(df, idx, _without_identity(map_a2_row_to_apr_record(xlsm_row, identity)))
    return len(pairs)


def _resolve_multi_xlsm(matches, identity, df, identity_index):
    """Resolve multiple XLSM candidates for one truncated identity.

    Returns (resolution, mapped_candidates_or_None, pairs_or_None):
        "collapsed" – all payloads equivalent; caller picks one from mapped_candidates
        "paired"    – each candidate matched to a unique DF row via phase counts
        "ambiguous" – unresolvable
    """
    mapped_candidates = [map_a2_row_to_apr_record(c, identity) for c in matches]
    if _all_mapped_payloads_equivalent(mapped_candidates):
        return "collapsed", mapped_candidates, None
    update_idxs = _identity_matches(identity_index, identity)
    pairs = _pair_xlsm_to_df_by_phase(matches, update_idxs, df)
    if pairs is not None:
        return "paired", None, pairs
    return "ambiguous", None, None


def _pair_xlsm_to_df_by_phase(xlsm_rows, df_idxs, df):
    """Pair XLSM candidates to DataFrame rows using phase count columns.

    Pass 1: match XLSM rows to DF rows that have non-zero phase data.
    Pass 2: assign remaining XLSM rows to skeleton DF rows (all-zero phases,
    typically from truncation that lost the phase counts).

    Returns list of (xlsm_row, df_index) if all pair uniquely, else None.
    """
    if len(xlsm_rows) != len(df_idxs):
        return None
    phase_cols = [col for _, col in _XLSM_TO_APR_PHASE]
    populated, skeletons = [], []
    for idx in df_idxs:
        (skeletons if all((safe_int(df.at[idx, c]) or 0) == 0 for c in phase_cols)
         else populated).append(idx)
    used_xlsm, pairs = set(), []
    for idx in populated:
        df_phases = {c: safe_int(df.at[idx, c]) or 0 for c in phase_cols}
        matched_i = None
        for i, xlsm_row in enumerate(xlsm_rows):
            if i in used_xlsm:
                continue
            xlsm_phases = {apr: safe_int(xlsm_row.get(xlsm, 0)) or 0
                           for xlsm, apr in _XLSM_TO_APR_PHASE}
            if all(xlsm_phases.get(c, 0) == v for c, v in df_phases.items()):
                matched_i = i
                break
        if matched_i is None:
            return None
        pairs.append((xlsm_rows[matched_i], idx))
        used_xlsm.add(matched_i)
    remaining = [i for i in range(len(xlsm_rows)) if i not in used_xlsm]
    if len(remaining) != len(skeletons):
        return None
    for xlsm_i, idx in zip(remaining, skeletons):
        pairs.append((xlsm_rows[xlsm_i], idx))
    return pairs


# Compact (letters and digits only) placeholders for the append screen: the one missing-information
# token set (`_MISSING_ID_TOKENS`, via `_is_missing_token`) plus the extra words that carry no identity.
_APPEND_PLACEHOLDERS = _MISSING_ID_TOKENS | {"", "NAN", "UNKNOWN", "NOTAPPLICABLE", "0", "TBD", "NOTAVAILABLE"}


def _append_identity_tokens(row):
    """Return canonical scope and same-field aliases without changing raw payloads."""
    scope = []
    tokens = set()
    for field in IDENTITY_KEY_COLS:
        raw = _norm_str(row.get(field, ""))
        compact = re.sub(r"[^A-Z0-9]", "", raw)
        if field == "YEAR":
            try:
                number = Decimal(raw)
                year = number if _is_finite_integral(number) else None
            except (InvalidOperation, ValueError):
                year = None
            scope.append(year)
            continue
        if field in IDENTITY_KEY_COLS[:2]:
            scope.append(compact if compact not in _APPEND_PLACEHOLDERS else None)
            continue
        if compact in _APPEND_PLACEHOLDERS:
            continue
        numeric_alias = None
        if field != "STREET_ADDRESS":
            if not compact.strip("0"):
                continue
            if re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]*)?", raw):
                whole, _, fraction = raw.partition(".")
                if not fraction.strip("0"):
                    negative = whole.startswith("-")
                    digits = whole.lstrip("+-").lstrip("0")
                    if not digits:
                        continue
                    numeric_alias = ("-" if negative else "") + digits
        tokens.add((field, compact))
        if numeric_alias is not None:
            tokens.add((field, numeric_alias))
    return tuple(scope), frozenset(tokens)


def _screen_pending_appends(original_identity_rows, current_df, pending_bundles):
    """Withhold linked or insufficient proposals, retaining all origins for review."""
    if not pending_bundles:
        return [], []
    aliases = []
    probe_index = defaultdict(list)
    reasons = [set() for _ in pending_bundles]
    existing_evidence = [[] for _ in pending_bundles]
    pending_evidence = [[] for _ in pending_bundles]
    for ordinal, bundle in enumerate(pending_bundles):
        origins = []
        for origin, key in (("source", "identity"), ("mapped", "mapped")):
            raw_identity = {field: bundle[key].get(field, "") for field in IDENTITY_KEY_COLS}
            scope, tokens = _append_identity_tokens(raw_identity)
            origins.append((origin, raw_identity, scope, tokens))
            for token in sorted(tokens):
                probe_index[token].append((ordinal, origin, scope))
        aliases.append(origins)
        if any(part is None for part in origins[1][2]) or not origins[1][3]:
            reasons[ordinal].add("insufficient_append_identity")

    # Stream each snapshot with its own scope/tokens and reuse normalized pending origins.
    existing_targets = (
        (snapshot, loaded_ordinal, raw_identity, scope, tokens)
        for snapshot, frame in (("original", original_identity_rows), ("current", current_df))
        for loaded_ordinal, values in enumerate(frame[IDENTITY_KEY_COLS].itertuples(index=False, name=None), 1)
        for raw_identity in (dict(zip(IDENTITY_KEY_COLS, values)),)
        for scope, tokens in (_append_identity_tokens(raw_identity),)
    )
    pending_targets = (
        ("pending", (other, other_origin), raw_identity, scope, tokens)
        for other, origins in enumerate(aliases)
        for other_origin, raw_identity, scope, tokens in origins
    )
    # Invalid or already linked nodes still participate; every directed edge is retained.
    for snapshot, target_ordinal, raw_identity, scope, tokens in chain(existing_targets, pending_targets):
        for field, token in sorted(tokens.intersection(probe_index)):
            for ordinal, origin, proposal_scope in probe_index[(field, token)]:
                if snapshot == "pending" and target_ordinal[0] == ordinal:
                    continue
                if any(a is not None and b is not None and a != b
                       for a, b in ((scope[0], proposal_scope[0]), (scope[2], proposal_scope[2]))):
                    continue
                if snapshot != "pending":
                    reasons[ordinal].add("possible_existing_duplicate")
                    existing_evidence[ordinal].append({
                        "loaded_record_ordinal": target_ordinal, "snapshot": snapshot,
                        "matched_field": field, "matched_token": token,
                        "proposal_origin": origin, "existing_identity": raw_identity,
                    })
                else:
                    other, other_origin = target_ordinal
                    reasons[ordinal].add("possible_pending_duplicate")
                    other_bundle = pending_bundles[other]
                    pending_evidence[ordinal].append({
                        "pending_ordinal": other + 1,
                        "source_lines": other_bundle["ambiguity_context"]["source_info"]["source_lines"],
                        "source_identity": aliases[other][0][1], "mapped_identity": aliases[other][1][1],
                        "matched_field": field, "matched_token": token,
                        "proposal_origin": origin, "other_origin": other_origin,
                    })

    accepted, withheld = [], []
    for ordinal, bundle in enumerate(pending_bundles):
        if not reasons[ordinal]:
            # An appended row carries the source line's identity values, not the workbook's.
            accepted.append({**bundle["mapped"], **{c: bundle["identity"].get(c, "") for c in IDENTITY_KEY_COLS}})
            continue
        record = _build_ambiguity_record(
            "append_candidate_review", bundle["xlsm_candidate_count"],
            len({edge["loaded_record_ordinal"] for edge in existing_evidence[ordinal]}),
            **bundle["ambiguity_context"],
        )
        for key, value in (
            ("append_review_reasons", sorted(reasons[ordinal])),
            ("append_candidate_mapped_identity", aliases[ordinal][1][1]),
            ("append_existing_candidates", existing_evidence[ordinal]),
            ("append_pending_candidates", pending_evidence[ordinal]),
        ):
            # Missing/nonfinite raw cells remain explicit strings in strict JSON.
            plain_value = json.loads(json.dumps(value, default=str), parse_constant=str)
            record[key] = json.dumps(plain_value, sort_keys=True, allow_nan=False)
        withheld.append(record)
    return accepted, withheld


def _append_rows_with_dtype_defaults(df, mapped_rows):
    if not mapped_rows:
        return df
    numeric_cols = {col for col in df.columns if pd.api.types.is_numeric_dtype(df[col])}
    int64_cols = [col for col in df.columns if df[col].dtype == "Int64"]
    rows = []
    for mapped_row in mapped_rows:
        row = {}
        for col in df.columns:
            if col in mapped_row:
                row[col] = mapped_row[col]
            elif col in numeric_cols:
                row[col] = np.nan
            else:
                row[col] = ""
        rows.append(row)
    new = pd.DataFrame(rows, columns=df.columns)
    for col in df.columns:
        if isinstance(df[col].dtype, pd.StringDtype):  # keep the text columns pyarrow strings through the concat
            new[col] = new[col].astype(df[col].dtype)
    for col in int64_cols:
        converted = [_int64_value(v) for v in new[col]]
        if all(v is not None for v in converted):  # else the column degrades to object, as on update
            new[col] = pd.array(converted, dtype="Int64")
    return pd.concat([df, new], ignore_index=True)


def _print_summary_block(metrics):
    print("\n" + "=" * 70)
    print("PARSEFILTER REPAIR SUMMARY")
    print("=" * 70)
    for key, value in metrics:
        print(f"{key:<45} {value}")
    print("=" * 70)


def _process_truncated_identity(identity, identity_source_map, workbook_cache, df, identity_index, *,
                                restorations=None, workbook_differences=None):
    counters = {
        "upsert_update": 0,
        "upsert_append": 0,
        "upsert_paired": 0,
        "upsert_rows_via_pairing": 0,
        "upsert_unresolved": 0,
        "upsert_ambiguous": 0,
        "upsert_integrity_error": 0,
        "equivalent_duplicates_collapsed": 0,
        "upsert_dates_filled": 0,
        "upsert_dates_differing": 0,
    }
    records = []
    source_info = identity_source_map.get(_identity_key(identity), {"source_lines": [], "raw_row_count": 0})
    workbook_path = _resolve_workbook_path(identity)
    if workbook_path is None:
        counters["upsert_unresolved"] += 1
        return counters, records, None
    indexes = _load_a2_rows_with_indexes(workbook_path, workbook_cache)
    match_result = _find_a2_matches(indexes, identity)
    matches = match_result["candidates"]
    match_stage_used = match_result["match_stage_used"]
    excel_row_numbers = match_result["excel_row_numbers"]
    candidate_key_digest = _candidate_key_digest(matches)
    integrity_issue = _tracking_stage_integrity_issue(match_result, identity)
    ambiguity_ctx = dict(
        identity=identity,
        source_info=source_info,
        workbook_path=workbook_path,
        match_stage_used=match_stage_used,
        excel_row_numbers=excel_row_numbers,
        candidate_key_digest=candidate_key_digest,
    )
    if integrity_issue is not None:
        counters["upsert_integrity_error"] += 1
        records.append(
            _build_ambiguity_record(
                "xlsm_match_integrity_error", len(matches), 0, **ambiguity_ctx, integrity_issue=integrity_issue
            )
        )
        return counters, records, None
    if not matches:
        counters["upsert_unresolved"] += 1
        return counters, records, None
    if len(matches) > 1:
        matches = _narrow_by_line_fields(matches, identity)
        excel_row_numbers = _candidate_excel_row_numbers(matches)
        ambiguity_ctx.update(excel_row_numbers=excel_row_numbers,
                             candidate_key_digest=_candidate_key_digest(matches))
    if len(matches) == 1:
        mapped = map_a2_row_to_apr_record(matches[0], identity)
    else:
        resolution, payload, pairs = _resolve_multi_xlsm(matches, identity, df, identity_index)
        if resolution == "paired":
            _count_date_changes(counters, df, pairs, identity, workbook_differences)
            counters["upsert_rows_via_pairing"] += _apply_paired_upserts(pairs, df, identity)
            if restorations is not None:
                restorations.extend((int(idx) + 1, "workbook_pair", workbook_path) for _, idx in pairs)
            counters["upsert_paired"] += 1
            return counters, records, None
        if resolution == "ambiguous":
            counters["upsert_ambiguous"] += 1
            records.append(
                _build_ambiguity_record("xlsm_multi_match", len(matches), 0, **ambiguity_ctx)
            )
            return counters, records, None
        mapped = payload[_deterministic_candidate_index(excel_row_numbers)]
        counters["equivalent_duplicates_collapsed"] += 1
    update_idxs = _identity_matches(identity_index, identity)
    if len(update_idxs) > 1:
        pairs = _pair_xlsm_to_df_by_phase(matches, update_idxs, df)
        if pairs is None:
            counters["upsert_ambiguous"] += 1
            records.append(
                _build_ambiguity_record("df_multi_match", len(matches), len(update_idxs), **ambiguity_ctx)
            )
            return counters, records, None
        _count_date_changes(counters, df, pairs, identity, workbook_differences)
        counters["upsert_rows_via_pairing"] += _apply_paired_upserts(pairs, df, identity)
        if restorations is not None:
            restorations.extend((int(idx) + 1, "workbook_pair", workbook_path) for _, idx in pairs)
        counters["upsert_paired"] += 1
        return counters, records, None
    if len(update_idxs) == 1:
        counters["upsert_dates_filled"], counters["upsert_dates_differing"] = _date_changes(
            df, update_idxs[0], mapped, workbook_differences)
        _apply_mapped_to_df_row(df, update_idxs[0], _without_identity(mapped))
        counters["upsert_update"] += 1
        if restorations is not None:
            restorations.append((int(update_idxs[0]) + 1, "workbook_update", workbook_path))
        return counters, records, None
    counters["upsert_append"] += 1
    return counters, records, {
        "identity": dict(identity), "mapped": mapped,
        "ambiguity_context": ambiguity_ctx, "xlsm_candidate_count": len(matches),
    }


def _structural_changes(df, reconstructed, rejects, repair_sources, restorations, ambiguous):
    """Translate P0/P1 repairs to verification records at their respective source positions."""
    changes = {}

    def record(row, action, rule, src, note):
        key = (src, action) if src is not None else (None, action, len(changes))
        if key in changes:
            changes[key]["note"] += " | " + note
        else:
            changes[key] = {
                **{field: _text_raw(row.get(field)) for field in _LOG_IDENTITY},
                "src": src, "filing_year": _text_raw(row.get("YEAR")),
                "action": action, "rule": rule, "note": note,
            }

    for repair in reconstructed:
        line = repair["source_line"]
        action = "row_realigned" if repair["repair"] == "overwide_trim" else "row_reconstructed"
        src = repair_sources.get(line)
        row = df.iloc[src - 1] if src is not None else repair
        record(row, action, repair["repair"], src,
               f"line={line}, repair={repair['repair']}, columns_rebuilt={repair['columns_rebuilt']}, "
               f"columns_lost={repair['columns_lost']}")
    for reject in rejects:
        row = dict(zip(df.columns, json.loads(reject["fields"])))
        record(row, "row_realigned", "overwide_unrepaired", None,
               f"line={reject['source_line']}, width={reject['width']}")
    for src, rule, workbook in restorations:
        record(df.iloc[src - 1], "row_truncation_restored", rule, src,
               f"source workbook={Path(workbook).name}" if workbook is not None else "source workbook")
    for item in ambiguous:
        rule = item["ambiguity_stage"]
        record(item, "row_upsert_ambiguous", rule, None, json.dumps(item, default=str, sort_keys=True))
    return list(changes.values())


# ---- Stage engine (P5-P8): date corrections, rows, cells, granularity, materialize and write ----------
# A stage counts in the year of its own date (R1). An entered date that is a typo is read under an
# interpretation for counting only; the cell keeps its entered value (Diego, 2026-11-25: log entry
# errors, never rewrite them). Entry point: `apply_stage_rules`.

DATE_CORRECTIONS_PATH = _THIS_DIR / "reference" / "date_corrections.json"
# Entry fields that are not identity columns of the cell they correct.
_ENTRY_NON_IDENTITY = frozenset({"stage", "date_as_entered", "interpreted_date", "reason", "source"})
# The record identity of a verification-log record (openspec, Outputs item 4).
_LOG_IDENTITY = ("JURIS_NAME", "CNTY_NAME", "STREET_ADDRESS", "APN", "JURS_TRACKING_ID", "PROJECT_NAME",
                 "UNIT_CAT", "TENURE")
VERIFICATION_COLUMNS = ("src", *_LOG_IDENTITY, "filing_year", "stage", "stage_date", "stage_count",
                        "action", "rule", "destination_year", "related_src", "note")
TYPO_COLUMNS = (_LOG_IDENTITY[:2] + ("YEAR",) + _LOG_IDENTITY[2:]
                + ("stage", "kind", "value_as_entered", "interpreted_value", "reason", "source"))
SUMMARY_COLUMNS = ("action", "rule", "year", "stage", "records", "cells", "units")


def load_date_corrections(path=DATE_CORRECTIONS_PATH):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _text_raw(value):
    return "" if value is None or value is pd.NA or (not isinstance(value, str) and pd.isna(value)) else str(value)


def _entry_columns(entry):
    return [c for c in entry if c not in _ENTRY_NON_IDENTITY]


def _column_text(df, column):
    """A frame column as text as written (a missing cell is ""); YEAR as integer text."""
    if column == "YEAR":
        return df[column].map(lambda v: _norm_key("YEAR", v))
    return df[column].map(_text_raw)


def match_corrections(df, entries):
    """Per entry, the 0-based row positions of `df` whose identity columns (the entry's own fields, compared
    as written), stage date column and entered date equal the entry's."""
    jurisdictions = df["JURIS_NAME"].fillna("").groupby(df["JURIS_NAME"].fillna("")).indices if entries else {}
    matches = []
    for entry in entries:
        date_col = STAGES[entry["stage"]][1]
        positions = jurisdictions.get(entry["JURIS_NAME"], np.empty(0, dtype=int))
        candidate = df.iloc[positions]
        hit = _column_text(candidate, date_col) == entry["date_as_entered"]
        for column in _entry_columns(entry):
            if column == "JURIS_NAME":
                continue
            wanted = _norm_key("YEAR", entry[column]) if column == "YEAR" else _text_raw(entry[column])
            hit &= _column_text(candidate, column) == wanted
        matches.append(list(positions[hit.to_numpy()]))
    return matches


def _describe_date_entry(entry):
    return f"{entry['JURIS_NAME']} {entry['YEAR']} {entry['stage']} {entry['date_as_entered']}"


def interpret_dates(df, entries, *, matches=None):
    """P2b: ({(0-based row, stage): interpreted date}, change records). Every entry must match exactly one cell
    (ValueError naming the entry otherwise). `df` is not changed; each application is one `record_flagged`
    record with note `date_interpreted: <entered> -> <interpreted>: <reason>`."""
    overrides, log = {}, []
    if matches is None:
        matches = match_corrections(df, entries)
    for entry, rows in zip(entries, matches, strict=True):
        if len(rows) != 1:
            raise ValueError(f"date correction ({_describe_date_entry(entry)}) matches {'no cell' if not rows else str(len(rows)) + ' cells'}"
                             f" in the frame; it must match exactly one")
        pos = rows[0]
        overrides[(pos, entry["stage"])] = entry["interpreted_date"]
        _, date_col, count_col = STAGES[entry["stage"]]
        record = {"src": pos + 1, **{c: _text_raw(df.iloc[pos][c]) for c in _LOG_IDENTITY},
                  "filing_year": _norm_key("YEAR", df.iloc[pos]["YEAR"]), "stage": entry["stage"],
                  "stage_date": entry["date_as_entered"], "stage_count": _text_raw(df.iloc[pos][count_col]),
                  "action": "record_flagged", "rule": "", "destination_year": "", "related_src": "",
                  "note": f"date_interpreted: {entry['date_as_entered']} -> {entry['interpreted_date']}: {entry['reason']}"}
        log.append(record)
    return overrides, log


def build_cells(df, overrides=None, *, valid_years=VALID_YEARS):
    """P3: one record per cell of `df`, a DataFrame with `src` (1-based row), `stage`, `date` (as entered),
    `count`, `date_year` (the attributed year, the year of `overrides[(0-based row, stage)]` where an
    interpretation applies; <NA> for an undated cell), `compared` (the date P6 compares: the interpreted date where
    an interpretation applies, else `date`; C6-24), `filing_year`, `in_year`, `in_window`, `undated` and `tiers` (tuple of
    (column, integer value) for the stage's income-tier columns, 0 where a value is not an integer).
    A cell is a positive integer count with a readable date (`_stage_active_cells`); a positive
    count with no readable date, in a row with an integer YEAR, is an undated cell."""
    overrides = overrides or {}
    year, year_ok = _safe_int_array(df["YEAR"])
    tier_cols = stage_tier_cols(df.columns)
    parts = []
    for stage, (prefix, date_col, count_col) in STAGES.items():
        active, date_year = _stage_active_cells(df, date_col, count_col, year_ok)
        count, count_ok = _safe_int_array(df[count_col])
        undated = year_ok & count_ok & (count > 0) & ~active
        compared = np.array([_text_raw(v) for v in df[date_col].to_numpy()], dtype=object)
        for (pos, name), interpreted in overrides.items():
            if name == stage and active[pos]:
                date_year[pos] = extract_year_from_date(interpreted)
                compared[pos] = interpreted
        keep = np.flatnonzero(active | undated)
        tier_fields = tier_cols[prefix]
        tiers = [_safe_int_array(df[c]) for c in tier_fields]
        tier_patterns = {}
        tier_values = []
        for i in keep:
            vector = tuple(int(v[i]) if ok[i] else 0 for v, ok in tiers)
            # Most cells share a tier pattern. Keep the immutable pairs once within each stage.
            if vector not in tier_patterns:
                tier_patterns[vector] = tuple(zip(tier_fields, vector))
            tier_values.append(tier_patterns[vector])
        date_year_kept = pd.array(np.where(active[keep], date_year[keep], 0), dtype="Int64")
        date_year_kept[undated[keep]] = pd.NA
        parts.append(pd.DataFrame({
            "src": keep + 1, "stage": stage, "date": [_text_raw(v) for v in df[date_col].to_numpy()[keep]],
            "compared": compared[keep],
            "count": count[keep], "date_year": date_year_kept, "filing_year": year[keep],
            "in_year": active[keep] & (date_year[keep] == year[keep]),
            "in_window": active[keep] & np.isin(date_year[keep], list(valid_years)),
            "undated": undated[keep], "tiers": tier_values}))
    cells = pd.concat(parts, ignore_index=True)
    cells["_order"] = cells["stage"].map({name: i for i, name in enumerate(STAGES)})
    return cells.sort_values(["src", "_order"], kind="stable").drop(columns="_order").reset_index(drop=True)


# Diego's R-1 and R-2 rulings. The ignored columns affect whole-row comparisons only.
IDENTITY_IGNORED_COLUMNS = frozenset({"LATITUDE", "LONGITUDE", "STD_ADDRESS", "SCORE"})
SAME_FILING_ONE_DATE_DIFFERS = "one_unit_unless_evidence"

# The named Hemet C0 ruling, separate from general parcel validity.
_HEMET_COPY_SCOPE = {"JURIS_NAME": "HEMET", "CNTY_NAME": "Riverside", "PROJECT_NAME": "B2404-095",
                     "STREET_ADDRESS": "5343 AMARYLLIS ST."}
_HEMET_COPY_APNS = ("22197", "460-410-004")
_DATE_FALLBACK_NOTE = "missing_fact=which date is true; source=jurisdiction permit record"


@dataclass(frozen=True)
class RowDisposition:
    action: str
    rule: str
    related_src: int | None = None
    note: str = ""


@dataclass(frozen=True)
class CopyTypo:
    src: int
    related_src: int
    field: str
    value_as_entered: str
    rule: str
    reason: str = ""
    interpreted: str = ""


@dataclass(frozen=True)
class RowRuleResult:
    row_dispositions: dict[int, tuple[RowDisposition, ...]]
    notes_dispositions: dict[tuple[int, int, str], str]
    copy_typos: tuple[CopyTypo, ...]
    separate: frozenset = frozenset()  # (a, b, stage): same-filing rows whose counts differ while the dates agree (R4)


def _exact_groups(frame, columns):
    """Group repeated filed values by position, converting only the candidate rows to text."""
    repeated = np.flatnonzero(frame.duplicated(subset=list(columns), keep=False).to_numpy())
    groups = defaultdict(list)
    for offset, values in zip(repeated, _cell_values(frame.iloc[repeated].loc[:, list(columns)])):
        groups[tuple(values)].append(offset)
    return groups.values()


def _values_conflict(name, first, second):
    """C6-11 logging: a field conflicts only when both values are present and differ after normalization
    (APN digits with the `000` tolerance, year as a number, text trimmed, spaced once and case-folded)."""
    first, second = first.strip(), second.strip()
    if not first or not second:
        return False
    if name in ("APN", "PRIOR_APN"):
        x, y = _apn_digits(first), _apn_digits(second)
        return not _same_parcel(x, y) if x and y else first.casefold() != second.casefold()
    if name == "YEAR":
        return safe_int(first) != safe_int(second)
    return " ".join(first.casefold().split()) != " ".join(second.casefold().split())


def _missing_value(name, value):
    """Identity item 1 for one cell: blank or a missing token (`N/A`, `NA`, `NONE`, `NULL`); for the
    identifier columns also a value with no digit, a tracking-id placeholder or a placeholder or all-zero APN."""
    text = _text_stripped(value)
    if not text or _is_missing_token(text):
        return True
    if name == "JURS_TRACKING_ID":
        return not re.search(r"\d", text) or re.sub(r"[^A-Z0-9]", "", text.upper()) in _TRACKING_PLACEHOLDERS
    if name in ("APN", "PRIOR_APN"):
        return parcel_state(text) == "missing"
    return False


def _missing_by_code(name, uniques, codes):
    """Boolean array: the cell, given as an index into `uniques` (-1 is a missing cell), is missing under identity
    item 1 (see `_missing_value`)."""
    flags = np.array([_missing_value(name, value) for value in uniques] + [True], dtype=bool)
    return flags[codes]


def _missing_cells(column, name):
    """Boolean array: the cell is missing under identity item 1 (see `_missing_value`)."""
    codes, uniques = pd.factorize(column.astype(object))
    return _missing_by_code(name, uniques, codes)


def _hemet_copy_pairs(frame):
    """Find the uniquely matched malformed and intact rows in the ruled 69-column case."""
    if len(frame.columns) != 69:
        return
    scope = np.ones(len(frame), dtype=bool)
    for name, value in _HEMET_COPY_SCOPE.items():
        scope &= frame[name].eq(value).fillna(False).to_numpy(dtype=bool)
    positions = np.flatnonzero(scope)
    matched = frame.iloc[positions]
    comparison = [name for name in frame if name not in {"APN", "PRIOR_APN"}]
    parcels = _cell_values(matched[["APN", "PRIOR_APN"]])
    for group in _exact_groups(matched, comparison):
        by_value = [[positions[i] for i in group if tuple(parcels[i]) == (apn, apn)] for apn in _HEMET_COPY_APNS]
        malformed, intact = by_value
        if len(malformed) == len(intact) == 1:
            yield malformed[0], intact[0]


def _ordered_pair(a, b):
    return (a, b) if a < b else (b, a)


def select_same_filing_survivor(left, right, dates_supported_elsewhere):
    """Return the source and fallback note using the R-2 order for two P3 cells."""
    for supports in (
        (left.date in dates_supported_elsewhere, right.date in dates_supported_elsewhere),
        (left.in_year, right.in_year),
    ):
        if supports[0] != supports[1]:
            return (left.src if supports[0] else right.src), ""
    return min(left.src, right.src), _DATE_FALLBACK_NOTE


def _matched_later_filing_dates(a, b, stage, cells_at, other_filing_neighbors, evidence, removed):
    """Read stage/date/count agreement from rows directly linked to both copies."""
    a_cell, b_cell = cells_at[a, stage], cells_at[b, stage]
    matches = defaultdict(set)
    for other in other_filing_neighbors.get(a, ()):
        cell = cells_at.get((other, stage))
        if (other in removed or cell is None or cell.undated
                or cell.count != a_cell.count or cell.date not in (a_cell.date, b_cell.date)):
            continue
        peer = evidence.relations.get(_ordered_pair(b, other))
        if peer is not None and peer.verdict == "SAME" and all(
            evidence.case_verdicts.get((*_ordered_pair(src, other), stage)) != "two_units"
            for src in (a, b)
        ):
            matches[cell.filing_year].add(cell.date)
    return matches


def _one_date_merges(date_pairs, cells, other_filing_neighbors, evidence, removed):
    """Resolve every pair's evidence before applying merges in input order."""
    if not date_pairs:
        return
    sources = {src for pair in date_pairs for src in pair}
    relevant = sources | {other for src in sources for other in other_filing_neighbors.get(src, ())}
    cells_at = {(cell.src, cell.stage): cell for cell in cells.loc[cells["src"].isin(relevant)].itertuples(index=False)}
    choices = {}
    for (a, b), stage in sorted(date_pairs.items()):
        left, right = (cells_at.get((src, stage)) for src in (a, b))
        if (left is None or right is None or left.undated or right.undated
                or evidence.case_verdicts.get((a, b, stage)) == "two_units"):
            continue
        matches = _matched_later_filing_dates(a, b, stage, cells_at, other_filing_neighbors, evidence, removed)
        if any(len(dates) == 2 for dates in matches.values()):
            continue
        survivor, note = select_same_filing_survivor(left, right, set().union(*matches.values()))
        d1t = len(left.date) == len(right.date) and sum(x != y for x, y in zip(left.date, right.date)) == 1
        rule = "d1t" if d1t else "same_filing_one_date"
        choices[a, b] = (stage, survivor, rule, note)

    members = {}
    for (a, b), (stage, survivor, rule, note) in choices.items():
        if a in removed or b in removed:
            continue
        group_a, group_b = members.get(a, (a,)), members.get(b, (b,))
        if any(choices.get(_ordered_pair(x, y), (None,))[0] != stage for x in group_a for y in group_b):
            continue
        loser = b if survivor == a else a
        members[survivor] = group_a + group_b
        yield loser, RowDisposition("row_deduplicated", rule, survivor, note), (a, b)


def resolve_rows(frame, cells, evidence, *, source_positions=None):
    """P5 row verdicts for the P2-eligible frame and P3/P4 evidence.

    With a filtered frame, pass the original 1-based source positions and use them
    in the cell table too. Missing dispositions mean the row stays. The caller
    applies notes only for the returned stage and writes the typo payloads later.
    """
    positions = range(1, len(frame) + 1) if source_positions is None else tuple(source_positions)
    offsets = {src: offset for offset, src in enumerate(positions)}
    years, _ = _safe_int_array(frame["YEAR"])
    core_columns = [name for name in frame if name not in IDENTITY_IGNORED_COLUMNS]
    cross_filing = defaultdict(list)
    for (a, b), relation in evidence.relations.items():
        if relation.verdict == "SAME" and years[offsets[a]] != years[offsets[b]]:
            cross_filing[a].append(b)
            cross_filing[b].append(a)

    removed, flags, typos = {}, defaultdict(set), []

    def copy_row(loser, survivor, field, rule):
        removed[loser] = RowDisposition("row_deduplicated", rule, survivor)
        typos.append(CopyTypo(loser, survivor, field, _text_raw(frame.iloc[offsets[loser]][field]), rule))

    street = frame["STREET_ADDRESS"].to_numpy(copy=False)
    for (a, b), relation in sorted(evidence.relations.items()):
        if relation.suffix_entry:  # convention 16: the suffix difference is an entry error to log
            # a misspelled suffix (`CICLE`) is the entry error on its own record; otherwise the later record is logged
            bad, good = (a, b) if _MISSPELLED_SUFFIX.search(_text_raw(street[offsets[a]]).upper()) else (b, a)
            typos.append(CopyTypo(bad, good, "STREET_ADDRESS", _text_raw(street[offsets[bad]]), "address_suffix_entry",
                                  f"street suffix differs from source {good}", _text_raw(street[offsets[good]])))
        if relation.permit_one_char:  # C6-26: the permit id difference is an entry error to log
            typos.append(CopyTypo(b, a, "JURS_TRACKING_ID", _text_raw(frame.iloc[offsets[b]]["JURS_TRACKING_ID"]),
                                  "permit_id_one_char", f"permit id differs by one character from source {a}",
                                  _text_raw(frame.iloc[offsets[a]]["JURS_TRACKING_ID"])))

    for bad, good in _hemet_copy_pairs(frame):
        copy_row(positions[bad], positions[good], "APN", "malformed_apn_copy")

    tracks = frame["JURS_TRACKING_ID"].to_numpy(copy=False)
    addresses = frame["STREET_ADDRESS"].to_numpy(copy=False)
    names = frame["PROJECT_NAME"].to_numpy(copy=False)
    has_coordinates = {"LATITUDE", "LONGITUDE"} <= set(frame)
    coords = tuple(frame[name].to_numpy(copy=False) for name in ("LATITUDE", "LONGITUDE")) if has_coordinates else ()

    def coordinates_repeat(src):
        landed = tuple(_text_raw(values[offsets[src]]) for values in coords)
        return bool(landed) and all(v.strip() for v in landed) and any(
            landed == tuple(_text_raw(values[offsets[other]]) for values in coords)
            for other in cross_filing.get(src, ()))

    @functools.cache
    def unlabeled(src):
        """R3's exception: no permit (project numbers removed) and no street address with a house number.
        Depends on the record alone, so it is cached per src: the C6-1 copy test below asks it for the same
        rows once per column, and building a pandas row is the slow part."""
        offset = offsets[src]
        row = frame.iloc[offset]
        ctx_record = {"JURIS_NAME": row["JURIS_NAME"], "YEAR": years[offset]}
        projects = evidence.context.projects_of(ctx_record)
        text = _record_text(row)
        permit = permit_key(tracks[offset], projects) or _project_name_key(names[offset], projects, text)
        address = _parse_address(text)
        return not permit and (address is None or address.numbers is None)

    # each_row_counts (hand decision): every record the entry names is one residence, so R3 never removes it as a repeat
    each_row = {src for entry in getattr(evidence, "each_row_counts", ()) for src in entry["srcs"]}
    # a record a `stage_counts` entry counts is a residence the case names (S1-11: identical unnumbered rows count as filed)
    each_row |= {row[0] for entry in getattr(evidence, "stage_counts", ()) for row in entry["rows"] if row[1]}
    for group in _exact_groups(frame, core_columns):
        sources = [positions[offset] for offset in group if positions[offset] not in removed and positions[offset] not in each_row]
        if len(sources) < 2:
            continue
        if unlabeled(sources[0]):
            for src in sources:
                flags[src].add("unlabeled_identical_row")
            continue
        survivor = next((src for src in sources if coordinates_repeat(src)), sources[0])
        for src in sources:
            if src != survivor:
                removed[src] = RowDisposition("row_deduplicated", "identical_row", survivor)

    # Copies (C6-1, 2026-11-29): a row identical to another except one blank column, any column, merges into
    # the first intact row in file order; the blank field is logged. Rows are compared through per-column
    # codes: the sum of per-column hashes minus the tested column's hash finds the candidates, and the
    # codes of the other columns confirm each group exactly.
    codes = np.empty((len(frame), len(core_columns)), dtype=np.int64)
    column_hash = np.empty(codes.shape, dtype=np.uint64)
    rng = np.random.default_rng(0)
    text_values = {}  # a text or integer column's distinct values as text, in code order
    for j, name in enumerate(core_columns):
        codes[:, j], uniques = pd.factorize(frame[name].astype("string"))
        if isinstance(frame[name].dtype, (pd.StringDtype, pd.Int64Dtype)):
            text_values[j] = uniques
        column_hash[:, j] = (codes[:, j] + 2).astype(np.uint64) * (rng.integers(1, 2**62, dtype=np.uint64) | np.uint64(1))
        column_hash[:, j] ^= column_hash[:, j] >> np.uint64(29)
    row_hash = column_hash.sum(axis=1, dtype=np.uint64)
    for j, name in enumerate(core_columns):
        if j in text_values:  # `_missing_cells` read through the codes: the text of an integer is the cell's text
            blank_cells = _missing_by_code(name, text_values[j], codes[:, j])
        else:
            blank_cells = _missing_cells(frame[name], name)
        if not blank_cells.any() or blank_cells.all():
            continue
        is_id = name == "JURS_TRACKING_ID"
        keys = row_hash - column_hash[:, j]
        # a group acts only when it holds a blank row and an intact row, so only keys both kinds carry are grouped
        candidates = np.flatnonzero(np.isin(keys, keys[blank_cells]) & np.isin(keys, keys[~blank_cells]))
        others = [k for k in range(len(core_columns)) if k != j]
        groups = defaultdict(list)
        for offset in candidates:
            groups[tuple(codes[offset, others])].append(offset)
        for group in groups.values():
            # C6-1: a row that carries no non-project permit id and no street address with a house number is not
            # a copy of anything (R3 counts it one per row); the test is the row's own, and the rows of a group differ in one column only
            intact = next((o for o in group if not blank_cells[o] and positions[o] not in removed), None)
            if intact is None:
                continue
            blank = [o for o in group if blank_cells[o] and positions[o] not in removed and not unlabeled(positions[o])]
            if blank:
                for offset in blank:
                    copy_row(positions[offset], positions[intact], name,
                             "blank_id_copy" if is_id else "blank_field_copy")

    stage_dates = {stage: frame[date].to_numpy(copy=False) for stage, (_, date, _) in STAGES.items()}
    stage_counts = {stage: _safe_int_array(frame[count]) for stage, (_, _, count) in STAGES.items()}
    date_pairs = {}
    count_pairs = []
    # A `one_unit` case entry forces one unit for its stage (item 7), also where the rows share no link.
    forced = {(a, b): stage for (a, b, stage), relation in evidence.stage_relations.items()
              if relation.verdict == "SAME" and evidence.case_verdicts.get((a, b, stage)) in {"one_unit", "one_unit_concat_notes"}}
    candidates = {pair: (relation.verdict == "SAME") for pair, relation in evidence.relations.items()}
    for pair in forced:
        candidates.setdefault(pair, False)
    for (a, b), ordinary in candidates.items():
        if (not ordinary and (a, b) not in forced) or a in removed or b in removed:
            continue
        if a in each_row and b in each_row:
            continue  # both rows are residences a case names (S1-11): R-2 does not merge them
        left, right = offsets[a], offsets[b]
        if years[left] != years[right]:
            continue
        differing_dates = []
        for stage, dates in stage_dates.items():
            first, second = _text_raw(dates[left]), _text_raw(dates[right])
            if first != second:
                differing_dates.append(stage)
            else:
                counts, valid = stage_counts[stage]
                if ordinary and first and valid[left] and valid[right] and counts[left] != counts[right]:
                    count_pairs.append((a, b, stage))  # flagged below, unless R-2 merges one of the two away
        exempt = forced.get((a, b)) is not None and differing_dates == [forced[a, b]]
        if (SAME_FILING_ONE_DATE_DIFFERS != "one_unit_unless_evidence" or len(differing_dates) != 1
                or (not exempt and (any("unlabeled_identical_row" in flags.get(src, ()) for src in (a, b))
                                    or unlabeled(a) or unlabeled(b)))):
            continue
        stage = differing_dates[0]
        _, date_col, _ = STAGES[stage]
        # the rows' other cells are equal exactly when their C6-1 codes are: a code is the cell's text, -1 when missing
        unchanged = [k for k, name in enumerate(core_columns) if name != date_col]
        if np.array_equal(codes[left, unchanged], codes[right, unchanged]):
            date_pairs[a, b] = stage

    merged_at = {}  # row -> the pair whose R-2 merge removed it
    for loser, change, pair in _one_date_merges(date_pairs, cells, cross_filing, evidence, removed):
        removed[loser] = change
        merged_at[loser] = pair
    separate = set()
    for a, b, stage in count_pairs:
        # R4 compares the pairs in input order, each merge removing its row on the spot: a pair is flagged unless an
        # earlier pair's merge removed one of its rows (a later merge leaves the flag on the surviving row)
        if any(src in removed and (src not in merged_at or merged_at[src] < (a, b)) for src in (a, b)):
            continue
        for src in (a, b):
            if src not in removed:
                flags[src].add("same_filing_count_differs")
        if a not in removed and b not in removed:
            separate.add((min(a, b), max(a, b), stage))

    conflict_columns = ["YEAR", "APN", "PRIOR_APN", "STREET_ADDRESS", "JURS_TRACKING_ID", "PROJECT_NAME", "TENURE",
                        "NOTES", *(date for _, date, _ in STAGES.values())]
    conflict_columns = [name for name in conflict_columns if name in frame]
    # One cell by position (`iat`), not a whole pandas row per cell: the row build was the cost of this loop.
    column_at = {name: frame.columns.get_loc(name) for name in conflict_columns}
    for (a, b), relation in sorted(evidence.relations.items()):
        if relation.entry_rule and a not in removed and b not in removed:
            # C6-11: every value that conflicts between the merged records is logged as entered.
            for name in conflict_columns:
                first = _text_raw(frame.iat[offsets[a], column_at[name]])
                second = _text_raw(frame.iat[offsets[b], column_at[name]])
                if _values_conflict(name, first, second):
                    typos.append(CopyTypo(b, a, name, second, "duplicate_entry_conflict",
                                          f"{name} differs from source {a} ({relation.entry_rule})", first))

    def final_survivor(src):
        while src in removed:
            src = removed[src].related_src
        return src

    rows = {}
    for src in sorted(set(removed) | set(flags)):
        changes = [RowDisposition("record_flagged", rule) for rule in sorted(flags[src])]
        if src in removed:
            changes.append(replace(removed[src], related_src=final_survivor(src)))
        rows[src] = tuple(changes)
    notes = frame["NOTES"].to_numpy(copy=False)
    notes_dispositions = {(a, b, stage): verdict for (a, b, stage), verdict in evidence.case_verdicts.items()
                          if verdict == "two_units"  # C6-17: every pair kept separate by a `two_units` entry is flagged
                          or (verdict == "one_unit_concat_notes" and _text_raw(notes[offsets[a]]) != _text_raw(notes[offsets[b]]))}
    return RowRuleResult(rows, notes_dispositions,
                         tuple(replace(typo, related_src=final_survivor(typo.src)) for typo in typos),
                         frozenset(separate))


@dataclass(frozen=True, slots=True)
class CellDisposition:
    """A P6 action for a live (source, stage) cell, consumed by T5 and T6."""

    action: str
    rule: str
    destination_year: int | None = None
    related_src: int | None = None
    note: str = ""
    flags: tuple[str, ...] = ()


def _cell_value(cell):
    """The value P6 compares (C6-24: an interpreted cell compares by its interpreted date)."""
    return cell.compared, cell.count


def _entered_value(cell):
    """The value the case-file merges compare: the date as entered (C6-24: case-file matching stays on entered dates)."""
    return cell.date, cell.count


def _j1_choice(cells):
    """Diego's J1 ruling (2026-11-25), using the R-2 choice within a filing."""
    by_filing = defaultdict(list)
    for cell in cells:
        by_filing[cell.filing_year].append(cell)
    selected = {}
    for filing, members in by_filing.items():
        if len({_cell_value(cell) for cell in members}) == 1:
            selected[filing] = (members[0], "")
            continue
        supported = {_cell_value(cell) for cell in cells if cell.filing_year != filing}
        own_values = [_cell_value(cell) for cell in members]
        agreed = {value for value in own_values if value in supported}
        if len(agreed) == 1:
            selected[filing] = (members[own_values.index(next(iter(agreed)))], "")
        else:
            selected[filing] = (members[0], _DATE_FALLBACK_NOTE)
    first, last = selected[min(selected)], selected[max(selected)]
    return first if first[0].in_window else last if last[0].in_window else (None, "")


def _triangle_dropped_links(relations, live, evidence=None, interpreted=None):
    """C6-15 ownership and the C6-22 guard, in the reference's procedure (the reference is canonical).

    Records are every eligible row, not only those holding a counted cell. A record linked as the same project
    (SAME, or NEAR without evidence and without `unit_ne`) to two groups of records that are two projects
    (TWO_UNITS, UNRELATED, `unit_ne`) belongs to exactly one: the candidates are narrowed by each key that names
    some of them (permit key, unit designator, most shared stage events, parcel, a SAME link over a NEAR link),
    then the earliest filing and the lowest source decide. The links to the other conflicting groups that are two
    projects with the owner's group drop. Records are taken in a file-independent order (filing year, then the whole
    row) and the decisions repeat until none changes. Then C6-22: SAME links are taken in C6-15's ranking order
    (permit key, designator, shared stage events, parcel, canonical order) and a link that would join two groups
    holding a two-project pair is refused. `interpreted` maps (src, stage) to an interpreted date, which a shared
    stage event holds in place of the entered date (C6-24). Returns the dropped links."""
    interpreted = interpreted or {}
    record_of = getattr(evidence, "record_of", None)
    content_of = getattr(evidence, "content_of", None)
    unrelated = getattr(evidence, "unrelated", None)
    # a per-case `two_units` entry keeps its pair two projects wherever the pair is read (the reference's table holds
    # it as TWO_UNITS); here the stage-scoped relation carries it
    case_two = {(a, b) for (a, b, _), relation in getattr(evidence, "stage_relations", {}).items()
                if relation.verdict == "TWO_UNITS"}

    def record(src):
        return record_of(src) if record_of is not None else {}

    year_cache = {}

    def year_of(src):
        if src not in year_cache:
            year_cache[src] = safe_int(record(src).get("YEAR"))
            if year_cache[src] is None:
                year_cache[src] = 0
        return year_cache[src]

    nb = defaultdict(dict)
    same_set = set()
    same_adj = defaultdict(set)  # v in same_adj[u] exactly when pair_key(u, v) is in same_set
    for (a, b), relation in relations.items():
        if (a, b) in case_two:
            continue  # a pair kept separate by a case-file entry is not a link
        if (not relation.route and relation.components.get("address") != "unit_ne"
                and (relation.verdict == "SAME" or relation.verdict == "NEAR" and not relation.evidence)):
            nb[a][b] = nb[b][a] = relation
            if relation.verdict == "SAME":
                same_set.add((a, b))
                if a < b:
                    same_adj[a].add(b)
                    same_adj[b].add(a)

    related = {}

    def pair_key(p, q):
        return (p, q) if p < q else (q, p)

    def two_projects(p, q):
        key = pair_key(p, q)
        if key in case_two:
            return True
        relation = relations.get(key)
        if relation is None:  # never compared by blocking: relate the pair on demand
            if key not in related:
                related[key] = (record_of is None or relate(
                    record(key[0]), record(key[1]), evidence.context))
            relation = related[key]
            if relation is True:
                return True
        return relation.verdict in ("TWO_UNITS", "UNRELATED") or relation.components.get("address") == "unit_ne"

    stage_events = {}  # src -> per stage (date, count): the date interpreted where `interpreted` holds one

    def events_of(src):
        events = stage_events.get(src)
        if events is None:
            r = record(src)
            events = stage_events[src] = tuple(
                (interpreted.get((src, stage), date), count)
                for stage, (date, count) in zip(STAGES, _stage_cells(r)))
        return events

    shared_count = {}

    def shared(a, b):
        """Stage events the two records share: an equal non-blank date and an equal positive count."""
        key = pair_key(a, b)
        total = shared_count.get(key)
        if total is None:
            total = shared_count[key] = sum(
                1 for (date, count), (other_date, other_count) in zip(events_of(a), events_of(b))
                if date and date == other_date and count > 0 and count == other_count)
        return total

    def content(src):
        if content_of is not None:
            return content_of(src)
        return tuple(str(v) for v in record(src).values())

    dropped = set()
    order = sorted(nb, key=lambda src: (year_of(src), content(src), src))
    # A record's decision reads only the dropped state of its own links and of the SAME links between its partners.
    # It is taken again only when one of those changed since it was last taken: otherwise it would repeat itself and
    # drop nothing new.
    stale = set(order)
    changed = True
    while changed:
        changed = False
        for k in order:
            if k not in stale:
                continue
            stale.discard(k)
            partners = sorted(u for u in nb[k] if pair_key(k, u) not in dropped)
            if len(partners) < 2:
                continue
            # the partners joined through SAME links not dropped, each group in partner order and the groups in the
            # order of their first partner
            unseen = set(partners)
            group_of = {}
            for u in partners:
                if u not in unseen:
                    continue
                unseen.discard(u)
                group_of[u] = members = [u]
                for x in members:
                    for y in same_adj.get(x, set()) & unseen:
                        if pair_key(x, y) not in dropped:
                            unseen.discard(y)
                            group_of[y] = members
                            members.append(y)
            groups = defaultdict(list)
            for u in partners:
                groups[id(group_of[u])].append(u)
            groups = list(groups.values())
            conflicting = [g for x, g in enumerate(groups)
                           if any(any(two_projects(u, v) for u in g for v in h) for y, h in enumerate(groups) if y != x)]
            if not conflicting:
                continue
            cands = sorted(u for g in conflicting for u in g)
            rk = nb[k]

            def most_shared(cands):
                """The candidates sharing the most stage events with k, when that is at least one."""
                counts = [shared(k, u) for u in cands]
                best = max(counts)
                return [u for u, count in zip(cands, counts) if count == best > 0]

            narrowing = (  # each narrows the candidates it is given; an empty result keeps them
                lambda cands: [u for u in cands if rk[u].components.get("permit") == "equal"],
                lambda cands: [u for u in cands if rk[u].designator_equal],
                most_shared,
                lambda cands: [u for u in cands if rk[u].components.get("parcel") == "equal"],
                lambda cands: [u for u in cands if pair_key(k, u) in same_set],
                lambda cands: [u for u in cands if rk[u].components.get("category") == "equal"],  # C6-15: the same UNIT_CAT
            )
            for criterion in narrowing:
                hit = criterion(cands)
                if hit:
                    cands = hit
            owner = min(cands, key=lambda u: (year_of(u), u))
            owner_group = next(g for g in groups if owner in g)
            for g in conflicting:
                if g is not owner_group and any(two_projects(u, v) for u in g for v in owner_group):
                    for u in g:
                        if pair_key(k, u) not in dropped:
                            dropped.add(pair_key(k, u))
                            changed = True
                            stale.update((k, u))
                            if pair_key(k, u) in same_set:  # it no longer joins k and u as partners of a third record
                                stale.update(w for w in nb[k] if w in nb[u])

    # C6-22
    conflict = defaultdict(set)
    for (a, b), relation in relations.items():
        if relation.verdict == "TWO_UNITS" or relation.components.get("address") == "unit_ne":
            conflict[a].add(b)
            conflict[b].add(a)
    for a, b in (*case_two, *(unrelated or ())):  # case-file two-unit pairs and compared pairs that read UNRELATED
        conflict[a].add(b)
        conflict[b].add(a)
    canon = lambda src: (year_of(src), content(src))

    def link_rank(edge):
        relation = relations[edge]
        return (relation.components.get("permit") != "equal", not relation.designator_equal, -shared(*edge),
                relation.components.get("parcel") != "equal", sorted((canon(edge[0]), canon(edge[1]))))

    # Not `_UnionFind`: a link is refused when it would join a set to one it is forbidden from (C6-15), so the
    # union keeps each root's members and forbidden set beside the parent pointers.
    parent = {}
    group = {}
    forbidden = {}

    def root(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        group.setdefault(x, {x})
        forbidden.setdefault(x, set(conflict.get(x, ())))
        return x

    same_links = [edge for edge, relation in relations.items()
                  if relation.verdict == "SAME" and pair_key(*edge) not in dropped and edge not in case_two]
    for i, j in sorted(sorted(same_links), key=link_rank):  # ties keep the pairs' numeric order, as the reference does
        ri, rj = root(i), root(j)
        if ri == rj:
            continue
        refused = group[ri] & forbidden[rj]
        if not refused and unrelated is None:  # no compared-pair record (a stub): relate uncompared pairs on demand
            refused = any(pair_key(u, v) not in relations and two_projects(u, v) for u in group[ri] for v in group[rj])
        if refused:
            dropped.add(pair_key(i, j))
        else:
            parent[ri] = rj
            group[rj] |= group.pop(ri)
            forbidden[rj] |= forbidden.pop(ri)
    return {(a, b) for a, b in dropped} | {(b, a) for a, b in dropped}


_PLACEHOLDER_STREET_TEXT = re.compile(r"\bSEE\s+DESCRIPTION\b")


def _same_filing_copies_qualify(evidence, a, b):
    """C6-21: two SAME records of one filing count once only when they share an equal non-blank PROJECT_NAME
    (C6-7: a missing token is not a name) or both have a street address with a house number; a placeholder
    address (a house number of 9s, 5 or more digits, or the street text `SEE DESCRIPTION`) never qualifies."""
    if evidence.record_of is None:
        return True
    ra, rb = evidence.record_of(a), evidence.record_of(b)
    name = _norm_id(ra.get("PROJECT_NAME"))
    if name and name == _norm_id(rb.get("PROJECT_NAME")):
        return True
    for record in (ra, rb):
        text = _record_text(record)
        address = _parse_address(text)
        if address is None or address.numbers is None or _PLACEHOLDER_STREET_TEXT.search(text.upper()):
            return False
    return True


def resolve_cells(cells, evidence, rows):
    """Return one disposition per live P3 cell, retaining P4 and P5 stage scope.

    A record's same unit is defined by pair verdicts (P6 rules 2, 3, 5, 7 and 8): the SAME-connected cluster of its
    record (after C6-15 ownership and the C6-22 guard) plus its direct NEAR-without-evidence neighbours, applied
    cell by cell. `unit_ne` never joins (C6-19); a project row and a count-1 row are not related here (C6-6); rows
    kept as separate entries (R4) are not related at their stage."""
    removed = {src for src, changes in rows.row_dispositions.items()
               if any(change.action == "row_deduplicated" for change in changes)}
    preserved = {src for src, changes in rows.row_dispositions.items()
                 if any(change.rule in {"unlabeled_identical_row", "same_filing_count_differs"}
                        for change in changes)}
    separate = rows.separate
    live = cells.loc[~cells["src"].isin(removed)]
    interpreted = {(cell.src, cell.stage): cell.compared for cell in cells.itertuples(index=False)
                   if cell.compared != cell.date}
    triangle_dropped = _triangle_dropped_links(evidence.relations, live, evidence, interpreted)

    def classify(relation):
        if relation.verdict == "SAME":
            return "S"
        if (relation.verdict == "NEAR" and not relation.evidence and not relation.route
                and relation.components.get("address") != "unit_ne"):
            return "N"
        return None

    ordinary = {}
    for edge, relation in evidence.relations.items():
        kind = classify(relation)
        if kind and edge not in triangle_dropped:
            ordinary[edge] = kind
    actions = {}
    for stage, frame in live.groupby("stage", sort=False):
        stage_cells = {cell.src: cell for cell in frame.itertuples(index=False)}
        duplicate_of = {}
        # C6-11: one house entered twice in one filing counts its shared stage event once, whatever the triangle
        # ownership of a third record does to the pair's link.
        for (a, b), relation in sorted(evidence.relations.items()):
            if (relation.entry_rule and not relation.route and a in stage_cells and b in stage_cells
                    and stage_cells[a].filing_year == stage_cells[b].filing_year
                    and _cell_value(stage_cells[a]) == _cell_value(stage_cells[b])
                    and not (evidence.record_of is not None and stage_limit_applies(
                        _stage_cells(evidence.record_of(a)), _stage_cells(evidence.record_of(b))))):  # R-2 and R4 decide a stage with different dates
                duplicate_of.setdefault(b, duplicate_of.get(a, a))

        # Apply filed Notes pair decisions only to their approved stage and value.
        for (a, b, case_stage), directive in sorted(rows.notes_dispositions.items()):
            if case_stage != stage or directive != "one_unit_concat_notes":
                continue
            if a not in stage_cells or b not in stage_cells:
                continue
            first, second = stage_cells[a], stage_cells[b]
            if _entered_value(first) != _entered_value(second):
                continue
            kept, dropped = sorted((first, second), key=lambda cell: (not cell.in_year, cell.filing_year, cell.src))
            actions[dropped.src, stage] = CellDisposition("dedup", "case_file_merge", related_src=kept.src,
                                                           note="one_unit_concat_notes")
            del stage_cells[dropped.src]

        # the unit graph at this stage: a per-case entry for the stage replaces the ordinary reading of its pair
        kinds = dict(ordinary)
        for (a, b, case_stage), relation in evidence.stage_relations.items():
            if case_stage == stage:
                kind = classify(relation)
                if kind:
                    kinds[a, b] = kind
                else:
                    kinds.pop((a, b), None)
        sets = _UnionFind()

        near = defaultdict(list)
        for (a, b), kind in kinds.items():
            if kind == "S":
                sets.union(a, b)
            else:
                near[a].append(b)
                near[b].append(a)
        members = defaultdict(list)
        for src in stage_cells:
            members[sets.find(src)].append(src)

        def related(cell, other):
            return (other is cell or not (((cell.count > 1) != (other.count > 1) and 1 in (cell.count, other.count))
                                          or (min(cell.src, other.src), max(cell.src, other.src), stage) in separate))

        context_cache = {}

        def context(src):
            if src not in context_cache:
                cell = stage_cells[src]
                cluster = [stage_cells[s] for s in members[sets.find(src)] if not stage_cells[s].undated]
                cluster = [o for o in cluster if related(cell, o)]
                nearby = [stage_cells[s] for s in near.get(src, ()) if s in stage_cells and not stage_cells[s].undated]
                nearby = [o for o in nearby if related(cell, o)]
                others = [o for o in cluster + nearby if o is not cell]
                inyear = [o for o in others if o.in_year]
                owners = sorted((o for o in inyear if o.filing_year != cell.filing_year),
                                key=lambda o: (o.filing_year, o.src))
                context_cache[src] = SimpleNamespace(cluster=cluster, near=nearby, inyear=inyear, owners=owners)
            return context_cache[src]

        def offyear_group(src):
            return [o for o in context(src).cluster if not o.in_year and not context(o.src).owners]

        def conflict_decision(src):
            """P6 rule 5 (J1) for a cell, or None."""
            cell = stage_cells[src]
            group = offyear_group(src)
            if cell not in group or len({_cell_value(o) for o in group}) < 2:
                return None
            chosen, note = _j1_choice(group)
            if cell is chosen:
                return CellDisposition("relocate", "conflict_all_off_year", cell.date_year, note=note)
            return CellDisposition("blank", "conflict_all_off_year", related_src=chosen.src if chosen else None)

        def blanked_by_rule5(src):
            """True when the cell's own verdict is a rule-5 blank: such a partner is outside rule 8's near group."""
            cell = stage_cells[src]
            x = context(src)
            if cell.undated or cell.in_year:
                return False
            if any(_cell_value(o) == _cell_value(cell) for o in x.owners) or x.owners:
                return False
            decision = conflict_decision(src)
            return decision is not None and decision.action == "blank"

        def near_copies(src):
            cell = stage_cells[src]
            return [o for o in context(src).near
                    if not o.in_year and _cell_value(o) == _cell_value(cell) and o.filing_year != cell.filing_year
                    and not blanked_by_rule5(o.src)]

        def decide(src):
            cell = stage_cells[src]
            x = context(src)
            if cell.undated:
                twins = [o for s in members[sets.find(src)] + list(near.get(src, ())) if s in stage_cells
                         for o in [stage_cells[s]] if o is not cell and not o.undated
                         and o.filing_year != cell.filing_year and o.count == cell.count]
                if twins:
                    twin = min(twins, key=lambda o: (not o.in_year, o.filing_year, o.src))
                    return CellDisposition("dedup", "undated", related_src=twin.src)
                return CellDisposition("keep", "undated", cell.filing_year, flags=("undated_counted_in_filing_year",))
            if cell.in_year:
                rivals = [o for o in x.inyear if o.filing_year != cell.filing_year and _cell_value(o) != _cell_value(cell)]
                # S2-1: one home's stage held in-year by filings whose dates differ in year, with the same count,
                # counts once: permit and entitlement at the earlier date, completion at the later date.
                # Different counts are not S2-1's (every row counts as filed), so they keep the old flag.
                once = [o for o in rivals if o.count == cell.count and o.date_year != cell.date_year]
                if once:
                    group = [cell, *once]
                    pick = max if stage == "completion" else min
                    kept = pick(group, key=lambda o: (o.date_year, o.src))
                    if cell is not kept:
                        return CellDisposition("blank", "s2_1_once", related_src=kept.src)
                    return CellDisposition("keep", "in_year_owner", cell.date_year, flags=("s2_1_high_likelihood",))
                several = bool(rivals)
                return CellDisposition("keep", "in_year_owner", cell.date_year,
                                       flags=("several_in_year_owners",) if several else ())
            same_owners = [o for o in x.owners if _cell_value(o) == _cell_value(cell)]
            if same_owners:
                return CellDisposition("blank", "owned_elsewhere", related_src=same_owners[0].src)
            if x.owners:
                return CellDisposition("blank", "conflict_with_in_year_owner", related_src=x.owners[0].src)
            decision = conflict_decision(src)
            if decision is not None:
                return decision
            if not cell.in_window:
                return CellDisposition("blank", "out_of_window")
            same = [o for o in offyear_group(src) if _cell_value(o) == _cell_value(cell) and o.src not in preserved
                    and (o is cell or o.filing_year != cell.filing_year or _same_filing_copies_qualify(evidence, cell.src, o.src))]
            if cell in same and len(same) >= 2:  # P6 rule 7, also within one filing (C6-21)
                survivor = min(same + near_copies(src), key=lambda o: (o.filing_year, o.src))
                if cell is survivor:
                    return CellDisposition("relocate", "stale_carrier", cell.date_year)
                return CellDisposition("blank", "stale_carrier", related_src=survivor.src)
            near_group = near_copies(src)
            if near_group:  # P6 rule 8: two off-year copies of a NEAR pair, the earliest filing's copy relocates
                survivor = min(near_group + [cell], key=lambda o: (o.filing_year, o.src))
                if cell is survivor:
                    return CellDisposition("relocate", "near_unit_copy", cell.date_year)
                return CellDisposition("blank", "near_unit_copy", related_src=survivor.src)
            return CellDisposition("relocate", "only_record", cell.date_year)

        for src in stage_cells:
            actions[src, stage] = decide(src)
        # C6-11: the later copy is blanked only when the earlier copy's cell is still counted (kept or relocated)
        for src, first in duplicate_of.items():
            earlier = actions.get((first, stage))
            if src != first and (src, stage) in actions and earlier is not None and earlier.action in ("keep", "relocate"):
                # C6-17: the cell keeps every flag the rules gave it before the merge
                actions[src, stage] = CellDisposition("blank", "duplicate_entry", related_src=first,
                                                      flags=actions[src, stage].flags)
    return actions


_SAME_UNIT_BLANKS = frozenset({"owned_elsewhere", "conflict_with_in_year_owner", "conflict_all_off_year", "stale_carrier",
                               "near_unit_copy", "duplicate_entry", "case_file_merge", "granularity_subset"})


def apply_cell_decisions(cells, dispositions, evidence):
    """Per-case count decisions over the cell dispositions of P6 (and again of P7: an entry overrides P6 and R7 for its cells only).

    `count_from` (C6-18): the counted record's cell at the entry's stage counts as entered, kept in its filing year or
    relocated to its date year; each copy's cell is blanked (rule `count_from`, `note` the entry's source). The counted
    cell must exist and be dated, or the entry no longer describes the data and ValueError names it.
    `each_row_counts`: a cell of a record the entry names is one residence, so a same-unit rule never blanks it.
    Returns `dispositions` with the decisions applied (the same dict, mutated)."""
    count_from = getattr(evidence, "count_from", ())
    each_row = getattr(evidence, "each_row_counts", ())
    stage_counts = getattr(evidence, "stage_counts", ())
    if not count_from and not each_row and not stage_counts:
        return dispositions
    wanted = {(src, entry["stage"]) for entry in count_from for src in (entry["counted"], *entry["copies"])}
    wanted |= {(src, entry["stage"]) for entry in each_row for src in entry["srcs"]}
    wanted |= {(src, entry["stage"]) for entry in stage_counts for src, *_ in entry["rows"]}
    cell_at = {(cell.src, cell.stage): cell for cell in cells.itertuples(index=False) if (cell.src, cell.stage) in wanted}

    def counts(cell):
        if not cell.in_window:
            return CellDisposition("blank", "out_of_window")
        if cell.in_year:
            return CellDisposition("keep", "count_from", cell.date_year)
        return CellDisposition("relocate", "count_from", cell.date_year)

    for entry in count_from:
        key = entry["counted"], entry["stage"]
        cell = cell_at.get(key)
        if cell is None or cell.undated:
            raise ValueError(f"count_from counted record {entry['counted']} holds no dated {entry['stage']} cell "
                             f"({entry['juris']}); the entry no longer describes the data")
        dispositions[key] = counts(cell)
        for copy in entry["copies"]:
            if (copy, entry["stage"]) in dispositions:
                dispositions[copy, entry["stage"]] = CellDisposition("blank", "count_from", related_src=entry["counted"],
                                                                      note=entry["source"])
    for entry in each_row:
        for src in entry["srcs"]:
            key = src, entry["stage"]
            current = dispositions.get(key)
            if current is not None and current.rule in _SAME_UNIT_BLANKS and key in cell_at and not cell_at[key].undated:
                dispositions[key] = counts(cell_at[key])
    # `stage_counts` (S4 task 5): each named row counts its entered count in the settled year, or adds nothing (0).
    # A settled count other than the entered one is a running total (task 6), which keep/blank cannot express.
    for entry in stage_counts:
        for src, counted, year, counted_on in entry["rows"]:
            key = src, entry["stage"]
            cell = cell_at.get(key)
            if cell is None:
                raise ValueError(f"stage_counts {entry['case_id']}: record {src} holds no {entry['stage']} cell")
            if not counted:  # `counted_on`: the copy of the same home that carries the count, when the case names one
                dispositions[key] = CellDisposition("blank", "stage_counts", related_src=counted_on, note=entry["case_id"])
            elif counted != cell.count:
                raise ValueError(f"stage_counts {entry['case_id']}: record {src} enters {cell.count} at {entry['stage']}, "
                                 f"settled {counted}; a running total is task 6's")
            elif cell.in_year and year == cell.filing_year:
                dispositions[key] = CellDisposition("keep", "stage_counts", year, note=entry["case_id"])
            else:
                dispositions[key] = CellDisposition("relocate", "stage_counts", year, note=entry["case_id"])
    return dispositions


@dataclass(frozen=True)
class GranularityGroup:
    stage: str
    date: str
    sources: tuple[int, ...]
    classification: str


@dataclass(frozen=True)
class GranularityResult:
    cell_dispositions: dict[tuple[int, str], CellDisposition]
    groups: tuple[GranularityGroup, ...]


def _link_house_numbers(addresses, union):
    """Connect lists at their explicit points and sweep continuous ranges without expansion."""
    lists = {}
    points = defaultdict(list)
    sweep = []
    for src, address in addresses:
        if address.number_interval is not None:
            low, high = address.number_interval
            sweep.append((low, 0, src, high))
        for number in (address.link_numbers or address.numbers):
            if len(address.link_numbers or address.numbers) > 1:
                union(src, lists.setdefault(number, src))
            points[number].append(src)
            if number.isdigit():
                sweep.append((int(number), 1, src, 0))
    for number, src in lists.items():
        for peer in points[number]:
            union(src, peer)

    # Overlapping intervals are already connected. An interval ending furthest
    # to the right represents all still-open intervals.
    right_edge, covering = -1, None
    for number, is_point, src, high in sorted(sweep):
        if number <= right_edge:
            union(src, covering)
        if not is_point and high > right_edge:
            right_edge, covering = high, src


def _granularity_components(cells, record_at, context, links, apart=()):
    """P7 links within a single stage/date/jurisdiction/county event. `apart`: pairs of sources that a per-case
    `two_units` entry keeps out of R7; a link that would put two of them in one component is refused (links are
    taken in a fixed order, so the result does not depend on the file)."""
    parents = {c.src: c.src for c in cells}
    forbidden = defaultdict(set)
    component = {c.src: {c.src} for c in cells}
    for a, b in apart:
        if a in parents and b in parents:
            forbidden[a].add(b)
            forbidden[b].add(a)

    def root(src):
        while src != parents[src]:
            parents[src] = parents[parents[src]]
            src = parents[src]
        return src

    # Not `_UnionFind`: the lower root wins and a union across a forbidden pair is refused, keeping components.
    def union(a, b):
        a_root, b_root = root(a), root(b)
        if a_root == b_root:
            return
        if any(forbidden[x] & component[b_root] for x in component[a_root]):
            return
        low, high = min(a_root, b_root), max(a_root, b_root)
        parents[high] = low
        component[low] |= component.pop(high)

    first = {}
    addresses = defaultdict(list)
    parcel_cells = defaultdict(list)
    project_cells = defaultdict(list)
    for cell in cells:
        src = cell.src
        record = record_at(src)
        name = _norm_id(record.get("PROJECT_NAME"))  # C6-7: a missing name never links
        keys = [("name", name)] if name else []
        projects = context.projects_of(record)
        for key in permit_key(record.get("JURS_TRACKING_ID")):
            if key in projects:
                for index, form in enumerate(key[:2]):
                    project_cells[index, form].append((src, _key_prefix(key)))
        for key in _project_name_key(record.get("PROJECT_NAME"), (), _record_text(record)):
            if key in projects:  # C6-14: a permit id inside PROJECT_NAME is a project number too
                for index, form in enumerate(key[:2]):
                    project_cells[index, form].append((src, _key_prefix(key)))
        address = _record_address(record, context)[0]  # conventions 20, 22 and 23
        if address is not None and address.name:
            street_name = address.name
            for value in (record.get("APN"), record.get("PRIOR_APN")):
                if parcel_state(value) == "ok":
                    digits = _apn_digits(_text_stripped(value))
                    # item 4(A): R7's parcel key tolerates the `000` suffix (the reference's R7 does not tolerate `0000`: with
                    # it the equal project name `SFR` joins two projects, Montclair `5477`/`5479 Palo Verde`)
                    for parcel in {digits, digits[:-3] if digits.endswith("000") else digits}:
                        parcel_cells[parcel, street_name].append((src, address.direction))
            if address.numbers is not None:
                addresses[street_name, address.suffix].append((src, address))
        for key in keys:
            union(src, first.setdefault(key, src))

    # J3: records holding one project number link when their letters-only prefixes are compatible (Revision 116)
    for members in project_cells.values():
        by_prefix = {}
        for src, prefix in members:
            by_prefix.setdefault(prefix, []).append(src)
        prefixes = list(by_prefix)
        for x, p in enumerate(prefixes):
            for src in by_prefix[p]:
                union(src, by_prefix[p][0])
            for q in prefixes[x + 1:]:
                if _prefix_compatible(p, q):
                    union(by_prefix[p][0], by_prefix[q][0])
    # Convention 13: a directional on one side only (`pre`) is the same street; different directionals are not.
    for members in parcel_cells.values():
        by_direction = defaultdict(list)
        for src, direction in members:
            by_direction[direction].append(src)
        undirected = by_direction.get("", [])
        for direction, sources in by_direction.items():
            for src in (*sources, *(undirected if direction else ())):
                union(src, sources[0])
    for street_cells in addresses.values():
        by_direction = defaultdict(list)
        for src, address in street_cells:
            by_direction[address.direction].append((src, address))
        for direction, directed in by_direction.items():
            group = directed + (by_direction.get("", []) if direction else [])
            if any(len(address.link_numbers or address.numbers) > 1 for _, address in group):
                _link_house_numbers(group, union)
    for a, b in links:
        if a in parents and b in parents:
            union(a, b)

    groups = defaultdict(list)
    for cell in cells:
        groups[root(cell.src)].append(cell)
    return groups.values()


def _tier_distribution(cells):
    distribution = defaultdict(int)
    for cell in cells:
        for field, count in cell.tiers:
            distribution[field] += count
    return dict(distribution)


def resolve_granularity(frame, cells, evidence, dispositions, *, source_positions=None):
    """Resolve R7 over dated P6 survivors using their original filing years.

    `frame` contains the P4-eligible records. `cells` and `dispositions` use their
    1-based source positions, which may predate filtering. The returned groups
    describe the eligible pre-reconciliation components for the independent recount.
    """
    fields = ("JURIS_NAME", "CNTY_NAME", "YEAR", "STREET_ADDRESS", "APN", "PRIOR_APN",
              "JURS_TRACKING_ID", "PROJECT_NAME", "UNIT_CAT")
    columns = {name: frame[name].to_numpy(copy=False) for name in fields if name in frame}
    offsets = None if source_positions is None else {src: i for i, src in enumerate(source_positions)}

    def record_at(src):
        offset = src - 1 if offsets is None else offsets[src]
        return {name: values[offset] for name, values in columns.items()}

    links = defaultdict(list)
    apart = defaultdict(list)  # a `two_units` entry keeps its pair out of R7 (Bell Gardens 436401 against 80903)
    for (a, b, stage), verdict in evidence.case_verdicts.items():
        if verdict == "project_unit_reconcile":
            links[stage].append((a, b))
        elif verdict == "two_units":
            apart[stage].append((a, b))

    events = defaultdict(list)
    p7 = dispositions.copy()
    groups = []
    for cell in cells.itertuples(index=False):
        existing = dispositions.get((cell.src, cell.stage))
        if not cell.undated and existing is not None and existing.action in ("keep", "relocate"):
            offset = cell.src - 1 if offsets is None else offsets[cell.src]
            jurisdiction, county = (_norm_str(columns[name][offset]) for name in fields[:2])
            events[jurisdiction, county, cell.stage, cell.date].append(cell)

    def reconcile(group, stage, date):
        """R7 over one project and its unit rows: the filing with the largest total keeps its cells."""
        filings = defaultdict(list)
        for cell in group:
            filings[cell.filing_year].append(cell)
        if len(filings) < 2 or not any(cell.count > 1 for cell in group):
            return False
        totals = {year: sum(cell.count for cell in filed) for year, filed in filings.items()}
        mixed = any(any(c.count == 1 for c in filed) and any(c.count > 1 for c in filed)
                    for filed in filings.values())
        classification = "mixed" if mixed else "equal" if len(set(totals.values())) == 1 else "below"
        groups.append(GranularityGroup(stage, date, tuple(sorted(c.src for c in group)), classification))
        winner = min(filings, key=lambda year: (-totals[year],
                                                not any(cell.in_year for cell in filings[year]), year))
        kept = filings[winner]
        related_src = min(cell.src for cell in kept)
        unit_cells = [cell for cell in kept if cell.count == 1]
        unit_distributions = {}
        for year, filed in filings.items():
            if year == winner:
                continue
            project_cells = [cell for cell in filed if cell.count > 1]
            if project_cells and len(unit_cells) > sum(cell.count for cell in project_cells):
                unit_distributions[year] = _tier_distribution(project_cells)
            for cell in filed:
                key = cell.src, stage
                p7[key] = replace(p7[key], action="blank", rule="granularity_subset",
                                  destination_year=None, related_src=related_src)
        if unit_distributions:
            comparison = {"unit_tiers": {winner: _tier_distribution(unit_cells)},
                          "project_tiers": unit_distributions}
            comparison = "granularity_unit_sum_exceeds_project " + json.dumps(comparison, sort_keys=True)
            for cell in kept:
                key = cell.src, stage
                prior = p7[key]
                note = f"{prior.note}; {comparison}" if prior.note else comparison
                p7[key] = replace(prior, note=note, flags=(*prior.flags, "granularity_unit_sum_exceeds_project"))
        return True

    def belongs_to(unit, project):
        """C6-20: a unit row belongs to a project row of its event when its non-project permit id equals the project
        row's (C6-14 ids read from PROJECT_NAME count) or its building designator equals the project row's."""
        keys, addresses = [], []
        for src in (unit.src, project.src):
            record = record_at(src)
            projects = evidence.context.projects_of(record)
            keys.append(permit_key(record.get("JURS_TRACKING_ID"), projects)
                        + _project_name_key(record.get("PROJECT_NAME"), projects, _record_text(record)))
            addresses.append(_record_address(record, evidence.context)[0])
        if keys[0] and keys[1] and permit_relation(*keys) == "equal":
            return True
        return all(a is not None and a.designators for a in addresses) and set(addresses[0].designators) == set(addresses[1].designators)

    for (_, _, stage, date), members in events.items():
        if len({cell.filing_year for cell in members}) < 2 or not any(cell.count > 1 for cell in members):
            continue
        routed = {src for pair in links.get(stage, ()) for src in pair}  # `project_unit_reconcile` entries go to R7
        done = set()
        for group in _granularity_components(members, record_at, evidence.context, links.get(stage, ()), apart.get(stage, ())):
            if len({cell.filing_year for cell in group}) < 2 or not any(cell.count > 1 for cell in group):
                continue
            if sum(1 for cell in group if cell.count > 1) >= 2 and not any(cell.src in routed for cell in group):
                continue  # C6-20: an event holding two or more project rows is left to identity, unit rows included
            reconcile(group, stage, date)
            done.update(cell.src for cell in group)
        # C6-20's exception: in an event with two or more project rows, a unit row that belongs to exactly one project
        # row is subsumed by it as R7 says; project rows are never merged with each other
        project_rows = [cell for cell in members if cell.count > 1 and cell.src not in done]
        if sum(1 for cell in members if cell.count > 1) < 2:
            continue
        owned = defaultdict(list)
        for unit in (cell for cell in members if cell.count == 1 and cell.src not in done):
            owners = [project for project in project_rows if project.filing_year != unit.filing_year and belongs_to(unit, project)]
            if len(owners) == 1:
                owned[owners[0].src].append(unit)
        for project in project_rows:
            if owned.get(project.src):
                reconcile([project, *owned[project.src]], stage, date)
    return GranularityResult(p7, tuple(groups))


# S4-1: the running-total provenance columns, filled only on changed rows
PROVENANCE_COLUMNS = ("NO_ENTITLEMENTS_FILED", "NO_BUILDING_PERMITS_FILED", "NO_OTHER_FORMS_OF_READINESS_FILED", "CASE_ID")


@dataclass(frozen=True)
class MaterializedOutput:
    cleaned: pd.DataFrame
    verification: list[dict]
    typos: list[dict]


_ZERO_ENCODING = re.compile(r"\s*(?:[+-]?0+)?\s*")


def _materialize_rows(frame, kept, blanked, relocated, notes):
    """Copy base rows and one independent row per relocated cell, retaining the source column order.

    Consumes `frame`: each source column is deleted as soon as its output column is taken, so the
    input and the output are never both fully in memory. Nothing else may hold the columns.
    """
    dtypes = frame.dtypes
    tier_columns = stage_tier_cols(frame.columns)
    stages = {stage: [date, count, *tier_columns[prefix]] for stage, (prefix, date, count) in STAGES.items()}
    base_offsets = np.flatnonzero(kept)
    base_count = len(base_offsets)
    stage_order = {stage: pos for pos, stage in enumerate(STAGES)}
    relocated.sort(key=lambda cell: (cell[0], stage_order[cell[1]]))
    srcs, names, years = zip(*relocated) if relocated else ((), (), ())
    offsets = np.concatenate((base_offsets, np.asarray(srcs, dtype=np.int64) - 1))
    taken = []
    for column in dtypes.index:
        series = frame[column].iloc[offsets]
        series.index = pd.RangeIndex(len(series))
        taken.append(series)
        del frame[column]
    output = pd.concat(taken, axis=1, copy=False)
    del taken
    stage_names = np.asarray(names, dtype=object)

    for stage, columns in stages.items():
        removed_cells = np.concatenate((blanked[stage][base_offsets], stage_names != stage))
        output.loc[removed_cells, columns] = pd.NA
        _, count_col, *tiers = columns
        count, valid = _safe_int_array(output[count_col].iloc[:base_count])
        inactive = np.flatnonzero(~valid | (count <= 0))
        for tier in tiers:
            entered = output.loc[inactive, tier]
            # Leave existing zero encodings and blanks alone. An inactive cell cannot carry tiers.
            # The text of each distinct value is tested once (the column is never converted whole).
            codes, uniques = pd.factorize(entered)
            nonzero = np.fromiter((_ZERO_ENCODING.fullmatch(str(value)) is None for value in uniques),
                                  dtype=bool, count=len(uniques))
            stranded = np.zeros(len(entered), dtype=bool)
            stranded[codes >= 0] = nonzero[codes[codes >= 0]]
            if stranded.any():
                output.loc[entered.index[stranded], tier] = pd.NA
    base_notes = defaultdict(dict)
    for (src, stage), value in notes.items():
        if value and kept[src - 1] and not blanked[stage][src - 1]:
            base_notes[src][value] = None
    for src, additions_by_text in base_notes.items():
        pos = int(np.searchsorted(base_offsets, src - 1))
        existing = _text_raw(output.at[pos, "NOTES"])
        additions = [text for text in additions_by_text if text != existing]
        if additions:
            output.at[pos, "NOTES"] = " | ".join(filter(None, (existing, *additions)))
    if not relocated:
        return output

    output.loc[base_count:, "YEAR"] = pd.array(years, dtype=dtypes["YEAR"])
    for column in ("DEM_DES_UNITS", "DEM_OR_DES_UNITS", "DEM_DES_UNITS_OWN_RENT"):
        if column in dtypes:
            output.loc[base_count:, column] = pd.array(np.zeros(len(srcs), dtype=int), dtype=dtypes[column])
    for offset, key in enumerate(zip(srcs, names), base_count):
        if key in notes:
            existing = _text_raw(output.at[offset, "NOTES"])
            output.at[offset, "NOTES"] = " | ".join(filter(None, (existing, notes[key])))
    return output


def materialize(frame, cells, row_rules, dispositions, *, interpretations=(), correction_entries=(),
                invalid_sources=(), repair_changes=(), workbook_typos=(), ordinary_kept=None, published=()):
    """P8 uses the complete prefilter frame and P3–P7 decisions with original 1-based source positions.

    The caller supplies ordered P2b entries with their matching interpretation records, excluded
    P2 positions, and any P0/P1 structured verification and workbook-typo records.
    An ordinary-kept mask can carry unflagged dated keeps that need no individual log record.
    Consumes `frame`: its columns are deleted while the output is built.
    """
    reference_fields = (*_LOG_IDENTITY, "YEAR", "NOTES")
    source = {name: frame[name] for name in reference_fields}
    verification = list(repair_changes)
    typos = []
    flags = {}

    def event(src, action, rule, *, stage="", date="", count="", year=None, peer=None, note=""):
        return {"src": src, **{name: _text_raw(source[name].iat[src - 1]) for name in _LOG_IDENTITY},
                "filing_year": _text_raw(source["YEAR"].iat[src - 1]), "stage": stage, "stage_date": date,
                "stage_count": count, "action": action, "rule": rule, "destination_year": year,
                "related_src": peer, "note": note}

    def flag(record):
        key = record["src"], record["stage"], record["rule"]  # C6-17: every flag is kept
        existing = flags.get(key)
        if existing is None:
            flags[key] = record
        elif record["note"] and record["note"] != existing["note"]:
            existing["note"] = "; ".join(filter(None, (existing["note"], record["note"])))

    def typo(src, kind, *, stage="", entered="", interpreted="", reason="", **fields):
        identity = {name: _text_raw(source[name].iat[src - 1]) for name in _LOG_IDENTITY}
        identity["YEAR"] = _text_raw(source["YEAR"].iat[src - 1])
        typos.append({**identity, "kind": kind, "stage": stage, "value_as_entered": entered,
                      "interpreted_value": interpreted, "reason": reason, "source": src, **fields})

    for record, entry in zip(interpretations, correction_entries, strict=True):
        interpreted = entry["interpreted_date"]
        flag({**record, "rule": "date_interpreted",
              "destination_year": extract_year_from_date(interpreted)})
        typo(record["src"], "date_interpreted", stage=record["stage"], entered=entry["date_as_entered"],
             interpreted=interpreted, reason=entry["reason"])

    for record in workbook_typos:
        # P1 can include provenance fields from before the workbook update.
        fields = {name: value for name, value in record.items() if name not in {
            "source", "kind", "stage", "value_as_entered", "interpreted_value", "reason"}}
        typo(record["source"], record["kind"], stage=record["stage"], entered=record["value_as_entered"],
             interpreted=record["interpreted_value"], reason=record["reason"], **fields)
    for field in ("APN", "PRIOR_APN"):
        if field in frame:
            for src, value in enumerate(frame[field], 1):
                if apn_has_exponent_text(value):
                    typo(src, "apn_exponent_format", entered=value,
                         reason=f"{field} uses exponent notation. Original parcel identifier could not be recovered.")

    removed = {}
    for src, changes in row_rules.row_dispositions.items():
        for change in changes:
            if change.action == "row_deduplicated":
                removed[src] = change
            else:
                flag(event(src, change.action, change.rule, peer=change.related_src,
                           note=change.note or change.rule))
    for copy in row_rules.copy_typos:
        typo(copy.src, copy.rule, entered=copy.value_as_entered, interpreted=copy.interpreted,
             reason=copy.reason or f"{copy.field} copy of source {copy.related_src}")

    kept = ordinary_kept if ordinary_kept is not None else np.zeros(len(frame), dtype=bool)
    blanked = {stage: np.zeros(len(frame), dtype=bool) for stage in STAGES}
    relocated = []
    notes = {}
    duplicates_logged = set()
    counts = {stage: frame[count_col] for stage, (_, _, count_col) in STAGES.items()}
    dates = {stage: frame[date_col] for stage, (_, date_col, _) in STAGES.items()}
    for src, stage, date, filing_year, undated in cells[
            ["src", "stage", "date", "filing_year", "undated"]].itertuples(index=False, name=None):
        if src not in removed:
            outcome = dispositions[src, stage]
            if outcome.action == "keep" and not (outcome.flags or undated):
                kept[src - 1] = True
                continue
        stage_count = _text_raw(counts[stage].iat[src - 1])
        entry = {"stage": stage, "date": date, "count": stage_count}
        if src in removed:
            change = removed[src]
            duplicates_logged.add(src)
            verification.append(event(src, change.action, change.rule, peer=change.related_src,
                                      note=change.note, **entry))
            continue

        if outcome.action == "keep":
            kept[src - 1] = True
        else:
            blanked[stage][src - 1] = True
            rule = outcome.rule
            note = outcome.note
            if outcome.action == "relocate":
                relocated.append((src, stage, outcome.destination_year))
                action = "stage_relocated"
            else:
                action = "stage_blanked"
                if outcome.related_src is not None:
                    discarded_notes = _text_raw(source["NOTES"].iat[src - 1])
                    if discarded_notes:
                        note = "; ".join(filter(None, (note, f"discarded_notes={discarded_notes}")))
                if outcome.rule == "undated":
                    rule = "undated_copy"
            verification.append(event(src, action, rule, year=outcome.destination_year,
                                      peer=outcome.related_src, note=note, **entry))
            if (action == "stage_blanked" and outcome.rule in {"conflict_with_in_year_owner", "conflict_all_off_year", "count_from"}
                    and outcome.related_src is not None):
                # C6-18: the count that loses to the kept filing's different count is logged as entered.
                kept_count = _text_raw(counts[stage].iat[outcome.related_src - 1])
                if stage_count != kept_count:
                    typo(src, "conflicting_count", stage=stage, entered=stage_count, interpreted=kept_count,
                         reason=f"{stage} count differs from the kept count of source {outcome.related_src}"
                                + (f"; {outcome.note}" if outcome.rule == "count_from" else ""))
            if action == "stage_blanked" and outcome.rule in {"count_from", "s2_1_once"}:
                # a `count_from` copy whose date differs from the counted cell's: the copy's date is logged as entered
                kept_date = _text_raw(dates[stage].iat[outcome.related_src - 1])
                if date != kept_date:
                    typo(src, "duplicate_entry_conflict", stage=stage, entered=date, interpreted=kept_date,
                         reason=f"{stage} date differs from the counted date of source {outcome.related_src}"
                                + (f"; {outcome.note}" if outcome.note else "; S2-1: counted once"))

        for token in outcome.flags:
            flag(event(src, "record_flagged", token, year=outcome.destination_year,
                       peer=outcome.related_src, note="; ".join((*outcome.flags, outcome.note)).rstrip("; "),
                       **entry))
        if undated:
            if outcome.rule == "undated" and outcome.action == "dedup":
                peer_year = dispositions[outcome.related_src, stage].destination_year
                if peer_year is None:
                    _, date_col, _ = STAGES[stage]
                    peer_year = extract_year_from_date(frame[date_col].iat[outcome.related_src - 1])
                interpreted = f"deduplicated against dated {peer_year} row"
            else:
                interpreted = f"counted in filing year {filing_year}"
            typo(src, "undated_positive_count", stage=stage, entered=date, interpreted=interpreted,
                 reason="Positive stage count with no readable date")
        if outcome.note == "one_unit_concat_notes":
            surviving = outcome.related_src, stage
            survivor = dispositions[surviving]
            if survivor.action in ("keep", "relocate"):
                notes[surviving] = _text_raw(source["NOTES"].iat[src - 1])
                # C6-17: the flag marks the row whose NOTES were concatenated, at row level only
                flag(event(outcome.related_src, "record_flagged", "one_unit_concat_notes", peer=src,
                           note=f"one_unit_concat_notes: added notes from source {src}"))

    for (a, b, stage), verdict in row_rules.notes_dispositions.items():
        if verdict == "two_units":
            _, date_col, count_col = STAGES[stage]
            for src, peer in ((a, b), (b, a)):
                counted = dispositions.get((src, stage))  # an ordinary kept cell has no entry: it is counted
                if src in removed or (counted is not None and counted.action not in ("keep", "relocate")):
                    continue  # only the counted cells carry the flag
                flag(event(src, "record_flagged", "two_units", stage=stage,
                           date=_text_raw(frame[date_col].iat[src - 1]), count=_text_raw(frame[count_col].iat[src - 1]),
                           peer=peer, note="two_units: reviewed notes distinguish the units"))

    invalid = set(invalid_sources)
    for src in np.flatnonzero(~kept) + 1:
        if src in invalid:
            has_cell = False
            for stage, (_, date_col, count_col) in STAGES.items():
                entered_count = frame[count_col].iat[src - 1]
                if (safe_int(entered_count) or 0) > 0:
                    has_cell = True
                    verification.append(event(src, "row_removed", "invalid_filing_year", stage=stage,
                                              date=_text_raw(frame[date_col].iat[src - 1]), count=_text_raw(entered_count)))
            if not has_cell:
                verification.append(event(src, "row_removed", "invalid_filing_year"))
        elif src in removed:
            if src not in duplicates_logged:
                change = removed[src]
                verification.append(event(src, change.action, change.rule,
                                          peer=change.related_src, note=change.note))
        else:
            verification.append(event(src, "row_removed", "no_counted_stage"))

    verification.extend(flags.values())
    source.clear()  # these hold views of frame columns; drop them so the columns can be freed
    counts.clear()
    dates.clear()
    count_of = {stage: frame[count_col].copy() for stage, (_, _, count_col) in STAGES.items()} if published else {}
    base_offsets = np.flatnonzero(kept)
    cleaned = _materialize_rows(frame, kept, blanked, relocated, notes)
    for column in PROVENANCE_COLUMNS:
        cleaned[column] = pd.array([pd.NA] * len(cleaned), dtype="string")
    # S4-1 running totals: the published count and tiers replace the entered ones on the counted row; the entered
    # count goes to the stage's _FILED column and the case id to CASE_ID (several ids: a JSON array, sorted)
    position = {key: len(base_offsets) + i for i, key in enumerate((src, stage) for src, stage, _ in relocated)}
    tier_columns = stage_tier_cols(cleaned.columns)
    case_ids = defaultdict(set)
    for src, stage, count, tiers, case_id in published:
        prefix, _, count_col = STAGES[stage]
        pos = position.get((src, stage))
        if pos is None:
            if not kept[src - 1]:
                raise ValueError(f"running total {case_id}: record {src} is not in the cleaned output at {stage}")
            pos = int(np.searchsorted(base_offsets, src - 1))
        filed = _text_raw(count_of[stage].iat[src - 1])
        cleaned.at[pos, count_col] = int(count)  # the count and tier columns are whole numbers (Int64)
        for tier in tier_columns[prefix]:
            if tier in tiers:
                cleaned.at[pos, tier] = int(tiers[tier])
        cleaned.at[pos, count_col + "_FILED"] = filed
        case_ids[pos].add(case_id)
        verification.append({**{k: "" for k in ("JURIS_NAME", "CNTY_NAME", "STREET_ADDRESS", "APN", "JURS_TRACKING_ID",
                                                  "PROJECT_NAME", "UNIT_CAT", "TENURE")},
                              "src": src, "filing_year": "", "stage": stage, "stage_date": "", "stage_count": str(count),
                              "action": "stage_count_published", "rule": "running_total", "destination_year": None,
                              "related_src": None, "note": f"{case_id}; filed {filed}"})
    for pos, ids in case_ids.items():
        cleaned.at[pos, "CASE_ID"] = sorted(ids)[0] if len(ids) == 1 else json.dumps(sorted(ids))
    return MaterializedOutput(cleaned, verification, typos)


def apply_stage_rules(frame, valid_years=VALID_YEARS, disambiguation=None, *,
                      require_all_corrections=False, repair_changes=(), workbook_typos=(), match_count_entries=True):
    """Apply P2–P8, returning the cleaned frame and (verification records, typo records).

    `match_count_entries`: apply the hand decisions `count_from` and `each_row_counts` (C6-18). Each is matched strictly
    against the records of its jurisdiction (`match_count_from`, `match_each_row_counts`: a side with no
    record, several records or a wrong `src`, or a record count other than `rows`, raises), so a partial frame that
    holds some of a jurisdiction's records but not every side of its entries needs False or its own case file.

    Consumes `frame`: its columns are deleted while the output is built, so the caller must not
    read it afterwards (pass `frame.copy()` to keep it).
    """
    columns = frame.columns
    valid_years = tuple(valid_years)
    years, known_years = _safe_int_array(frame["YEAR"])
    eligible = known_years & np.isin(years, valid_years)
    work_columns = {*_LOG_IDENTITY, "PRIOR_APN", "NOTES"}
    work_columns.update(column for _, date, count in STAGES.values() for column in (date, count))
    missing = sorted(work_columns.difference(frame.columns))
    work = frame.reindex(columns=[*frame, *missing], fill_value="") if missing else frame
    if missing:
        for column in columns:
            del frame[column]

    entries = [entry for entry in load_date_corrections()
               if safe_int(entry["YEAR"]) in valid_years]
    sources = np.flatnonzero(eligible)
    # P2b reads only the identity, YEAR, stage date/count and entry columns of the eligible rows; the
    # jurisdiction loop takes its full rows from `work` itself, so no second copy of the frame is made.
    read_columns = {*_LOG_IDENTITY, "YEAR", *(c for _, date, count in STAGES.values() for c in (date, count)),
                    *(c for entry in entries for c in _entry_columns(entry))}
    accepted = work if eligible.all() else pd.DataFrame(
        {c: work[c].iloc[sources] for c in work.columns if c in read_columns})
    matches = match_corrections(accepted, entries)
    if not require_all_corrections:
        present = [(entry, matched) for entry, matched in zip(entries, matches, strict=True) if matched]
        entries = [entry for entry, _ in present]
        matches = [matched for _, matched in present]
    offsets, interpretations = interpret_dates(accepted, entries, matches=matches)
    for record in interpretations:
        record["src"] = int(sources[record["src"] - 1]) + 1

    # Identity, duplicate and project links are scoped to a jurisdiction. Process one
    # at a time and keep only the fields P8 reads from P3 once P7 is decided.
    memberships = _per_distinct_value(accepted["JURIS_NAME"], _norm_str)
    by_jurisdiction = accepted.groupby(memberships, sort=False).indices
    cell_columns = ["src", "stage", "date", "filing_year", "undated"]
    path = [] if disambiguation is None else [disambiguation]
    count_entries = load_count_from(*path) if match_count_entries else []
    each_row_entries = load_each_row_counts(*path) if match_count_entries else []
    stage_count_entries = load_stage_counts(*path) if match_count_entries else []
    cell_parts, row_dispositions, notes_dispositions, copy_typos, dispositions = [], {}, {}, [], {}
    published_all = []
    ordinary_kept = np.zeros(len(work), dtype=bool)
    for indices in by_jurisdiction.values():
        local = work.iloc[sources[indices]]
        positions = sources[indices] + 1
        overrides = {(i, stage): offsets[entry] for i, index in enumerate(indices)
                     for stage in STAGES if (entry := (index, stage)) in offsets}
        cells = build_cells(local, overrides, valid_years=valid_years)
        cells["src"] = positions[cells["src"].to_numpy() - 1]
        evidence = build_row_identity(local, disambiguation, source_positions=positions,
                                                   interpreted={(i + 1, stage): date for (i, stage), date in overrides.items()})
        raw_juris = set(map(_raw, local["JURIS_NAME"]))
        evidence = replace(
            evidence,
            count_from=tuple(match_count_from(local, [e for e in count_entries if e["juris"] in raw_juris], positions)),
            each_row_counts=tuple(match_each_row_counts(
                local, [e for e in each_row_entries if e["juris"] in raw_juris], positions)),
            stage_counts=tuple(match_stage_counts(
                local, [e for e in stage_count_entries if e["juris"] in raw_juris], positions)))
        published_all.extend(p for e in evidence.stage_counts for p in e.get("published", ()))
        rows = resolve_rows(local, cells, evidence, source_positions=positions)
        p6 = apply_cell_decisions(cells, resolve_cells(cells, evidence, rows), evidence)
        p7 = resolve_granularity(local, cells, evidence, p6, source_positions=positions)
        apply_cell_decisions(cells, p7.cell_dispositions, evidence)  # an entry also overrides R7, for its own cells
        row_dispositions.update(rows.row_dispositions)
        notes_dispositions.update(rows.notes_dispositions)
        copy_typos.extend(rows.copy_typos)
        # P8 consults related dispositions for approved NOTES merges and undated twins.
        related = {(action.related_src, stage) for (_, stage), action in p7.cell_dispositions.items()
                   if action.related_src is not None}
        needs_record = np.ones(len(cells), dtype=bool)
        for index, (src, stage, undated) in enumerate(cells[["src", "stage", "undated"]].itertuples(
                index=False, name=None)):
            key = src, stage
            action = p7.cell_dispositions.get(key)
            if action is None:
                continue  # The materializer emits a record for each stage on a removed row.
            if action.action == "keep" and not (action.flags or undated):
                ordinary_kept[src - 1] = True
                needs_record[index] = False
            if needs_record[index] or key in related:
                dispositions[key] = action
        cell_parts.append(cells.loc[needs_record, cell_columns])
        del local, cells, evidence, rows, p6, p7
        # The parse caches hold one jurisdiction's addresses and permits; a record's pairs are all within its
        # jurisdiction, so clearing here keeps the hits and holds the peak to one jurisdiction's entries.
        _parse_address_text.cache_clear()
        _token_forms.cache_clear()

    del accepted, by_jurisdiction, memberships
    cells = pd.concat(cell_parts, ignore_index=True) if cell_parts else pd.DataFrame(columns=cell_columns)
    rows = RowRuleResult(row_dispositions, notes_dispositions, tuple(copy_typos))
    result = materialize(work, cells, rows, dispositions, interpretations=interpretations,
                         correction_entries=entries, invalid_sources=np.flatnonzero(~eligible) + 1,
                         repair_changes=repair_changes, workbook_typos=workbook_typos,
                         ordinary_kept=ordinary_kept, published=tuple(published_all))
    cleaned = result.cleaned.loc[:, [*columns, *PROVENANCE_COLUMNS]] if missing else result.cleaned
    return cleaned, (result.verification, result.typos)


def summarize_changes(verification):
    """Aggregate the same change records used for the optional verification CSV."""
    interpreted = {(r["src"], r["stage"]): r["destination_year"]
                   for r in verification if r["rule"] == "date_interpreted"}
    groups = defaultdict(lambda: [0, 0, 0])
    for change in verification:
        stage = change.get("stage", "")
        year = change.get("filing_year", "")
        if stage:
            year = (change.get("destination_year") or interpreted.get((change.get("src"), stage))
                    or extract_year_from_date(change.get("stage_date", "")) or year)
        summary = groups[change["action"], change["rule"], _text_raw(year), stage]
        summary[0] += 1
        if stage:
            summary[1] += 1
            summary[2] += safe_int(change.get("stage_count")) or 0
    return [dict(zip(SUMMARY_COLUMNS, (*group, *counts))) for group, counts in sorted(groups.items())]


def _write_records(path, columns, records):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        writer.writerows(records)


def _readback_count(path, metric, expected):
    with path.open(encoding="utf-8", newline="") as stream:
        rows = csv.reader(stream)
        next(rows, None)
        count = sum(1 for _ in rows)
    if count != expected:
        raise ValueError(f"{metric}: {path} has {count} records after writing, expected {expected}")
    print(f"{metric}={count}")
    return count


def write_prefilter(frame, path):
    """Write the P1 frame with the 1-based source position used by the verification log."""
    dump = frame.copy(deep=False)
    dump.insert(0, "src", np.arange(1, len(frame) + 1))
    dump.to_csv(path, index=False, lineterminator="\r\n")


def write_outputs(result, output_dir, *, verify_log=None):
    """P9 writes the three deliverables and an optional scratch verification log."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    cleaned_path = output_dir / "tablea2_cleaned_parsefilter_repair.csv"
    result.cleaned.to_csv(cleaned_path, index=False, lineterminator="\r\n")
    counts = {"rows_written_cleaned": _readback_count(cleaned_path, "rows_written_cleaned", len(result.cleaned))}
    summary = summarize_changes(result.verification)
    outputs = [
        (output_dir / "possible_typos.csv", TYPO_COLUMNS, result.typos, "possible_typos_written"),
        (output_dir / "cleaning_summary.csv", SUMMARY_COLUMNS, summary, "summary_records"),
    ]
    if verify_log is not None:
        outputs.append((Path(verify_log), VERIFICATION_COLUMNS, result.verification, "verify_log_records"))
    for path, columns, records, metric in outputs:
        _write_records(path, columns, records)
        counts[metric] = _readback_count(path, metric, len(records))
    return counts


def main(input_path=None, valid_years=VALID_YEARS, debug_records=None, *, verify_log=None,
         dump_prefilter=None, disambiguation=None):
    global _debug_records
    path = Path(input_path) if input_path is not None else apr_path
    print(f"Loading: {path}")
    _debug_records = [] if debug_records is not None else None
    with tempfile.TemporaryDirectory() as scratch:
        repaired_path = Path(scratch) / "repaired.csv"
        (n_openers, n_closers, closer_lines, host_closer_repairs, opener_lines, truncated,
         fired) = _repair_stream(path, repaired_path)
        truncated_rows = pd.DataFrame(truncated)
        load_path = repaired_path if fired else path
        df, overwide_rejects, reconstructed, record_counts = _load_repaired_records(load_path, opener_lines)
        rows_after_fix = df.attrs["rows_parsed_after_fix"]
        rows_before_fix = _count_csv_rows(path) if fired else rows_after_fix
    if debug_records is not None:
        _write_debug_records(debug_records, _debug_records)
        _debug_records = None
    opener_quote_kept_rows = df.attrs.get("opener_quote_kept_rows", [])
    repair_sources = df.attrs.get("repair_sources", {})
    rows_loaded_main_pipeline = len(df)
    int64_columns_loaded = [c for c in df.columns if df[c].dtype == "Int64"]

    identities = _dedupe_truncated_identities(truncated_rows)
    identity_source_map = _build_identity_source_map(truncated_rows)
    workbook_cache = {}
    identity_index = _build_identity_index(df) if len(identities) else {}
    upsert_update = 0
    upsert_append = 0
    upsert_paired = 0
    upsert_rows_via_pairing = 0
    upsert_unresolved = 0
    upsert_ambiguous = 0
    upsert_integrity_error = 0
    equivalent_duplicates_collapsed = 0
    upsert_dates_filled = 0
    upsert_dates_differing = 0
    ambiguous_records = []
    pending_appends = []
    restorations = []
    workbook_differences = []
    original_identity_rows = df[IDENTITY_KEY_COLS].copy() if len(identities) else None
    for _, identity in identities.iterrows():
        counters, identity_records, pending_append = _process_truncated_identity(
            identity, identity_source_map, workbook_cache, df, identity_index,
            restorations=restorations, workbook_differences=workbook_differences,
        )
        upsert_update += counters["upsert_update"]
        upsert_append += counters["upsert_append"]
        upsert_paired += counters["upsert_paired"]
        upsert_rows_via_pairing += counters["upsert_rows_via_pairing"]
        upsert_unresolved += counters["upsert_unresolved"]
        upsert_ambiguous += counters["upsert_ambiguous"]
        upsert_integrity_error += counters["upsert_integrity_error"]
        equivalent_duplicates_collapsed += counters["equivalent_duplicates_collapsed"]
        upsert_dates_filled += counters["upsert_dates_filled"]
        upsert_dates_differing += counters["upsert_dates_differing"]
        ambiguous_records.extend(identity_records)
        if pending_append is not None:
            pending_appends.append(pending_append)

    accepted_appends, withheld_appends = _screen_pending_appends(original_identity_rows, df, pending_appends)
    append_candidates_withheld = len(withheld_appends)
    upsert_append -= append_candidates_withheld
    upsert_ambiguous += append_candidates_withheld
    ambiguous_records.extend(withheld_appends)
    restorations.extend((src, "workbook_append", _resolve_workbook_path(mapped))
                        for src, mapped in enumerate(accepted_appends, len(df) + 1))
    df = _append_rows_with_dtype_defaults(df, accepted_appends)

    _resolved_total = (
        upsert_update + upsert_append + upsert_paired
        + upsert_ambiguous + upsert_unresolved + upsert_integrity_error
    )
    if _resolved_total != len(identities):
        raise AssertionError(
            "truncated identity accounting mismatch: "
            f"detected={len(identities)} update={upsert_update} append={upsert_append} "
            f"paired={upsert_paired} ambiguous={upsert_ambiguous} "
            f"unresolved={upsert_unresolved} integrity={upsert_integrity_error} "
            f"sum={_resolved_total}"
        )

    int64_columns_degraded = [c for c in int64_columns_loaded if df[c].dtype != "Int64"]
    opener_quote_cells_kept_after_cleanup = (
        int(df.loc[opener_quote_kept_rows, "NO_FA_DR"].astype(str).str.strip().eq('"').sum())
        if opener_quote_kept_rows else 0)
    truncated_rows_unresolved_after_xlsm = upsert_unresolved + upsert_ambiguous + upsert_integrity_error
    rows_after_upsert = len(df)

    if dump_prefilter is not None:
        write_prefilter(df, dump_prefilter)
    structural = _structural_changes(df, reconstructed, overwide_rejects, repair_sources, restorations,
                                     ambiguous_records)
    df_clean, (verification, typos) = apply_stage_rules(
        df, valid_years, disambiguation,
        require_all_corrections=path.resolve() == (_REPO_ROOT / "tablea2.csv").resolve(),
        repair_changes=structural, workbook_typos=workbook_differences,
    )
    del df
    output = MaterializedOutput(df_clean, verification, typos)
    write_outputs(output, _output_dir, verify_log=verify_log)

    metrics = [
        ("rows_parsed_before_fix", rows_before_fix),
        ("rows_parsed_after_fix", rows_after_fix),
        ("rows_loaded_main_pipeline", rows_loaded_main_pipeline),
        ("net_row_delta_after_minus_before", rows_after_fix - rows_before_fix),
        ("opener_replacements", n_openers),
        ("closer_replacements", n_closers),
        ("opener_quote_cells_kept_after_cleanup", opener_quote_cells_kept_after_cleanup),
        ("host_closer_repairs", host_closer_repairs),
        *record_counts.items(),
        ("reconstructed_rows", len({r["source_line"] for r in reconstructed if r["repair"] != "overwide_trim"})),
        ("reconstructed_rows_with_lost_columns", sum(1 for r in reconstructed if r["columns_lost"])),
        ("int64_columns_loaded", len(int64_columns_loaded)),
        ("int64_columns_degraded", len(int64_columns_degraded)),
        ("truncated_closer_rows", len(truncated_rows)),
        ("truncated_identities_detected", len(identities)),
        ("truncated_identities_resolved_update", upsert_update),
        ("truncated_identities_resolved_append", upsert_append),
        ("append_candidates_withheld", append_candidates_withheld),
        ("truncated_identities_resolved_paired", upsert_paired),
        ("truncated_rows_updated_via_pairing", upsert_rows_via_pairing),
        ("truncated_identities_unresolved", upsert_unresolved),
        ("truncated_identities_ambiguous", upsert_ambiguous),
        ("truncated_xlsm_match_integrity_errors", upsert_integrity_error),
        ("truncated_xlsm_equivalent_duplicates_collapsed", equivalent_duplicates_collapsed),
        ("workbook_dates_filled", upsert_dates_filled),
        ("workbook_dates_differing_from_csv", upsert_dates_differing),
        ("truncated_rows_unresolved_after_xlsm", truncated_rows_unresolved_after_xlsm),
        ("rows_after_upsert", rows_after_upsert),
        ("rows_dropped_invalid_year", len({r["src"] for r in verification if r["rule"] == "invalid_filing_year"})),
        ("dedup_rows_removed", len({r["src"] for r in verification if r["action"] == "row_deduplicated"})),
    ]
    _print_summary_block(metrics)
    print("int64_columns_loaded_list " + ",".join(int64_columns_loaded))
    print(f"Output cleaned data: {cleaned_path}")


def run_repair(base_dir: Path, output_dir: Path | None = None, input_path: Path | None = None,
               valid_years=VALID_YEARS, debug_records: Path | None = None, *,
               verify_log=None, dump_prefilter=None, disambiguation=None) -> None:
    _set_paths(base_dir, output_dir, input_path)
    try:
        _output_dir.mkdir(parents=True, exist_ok=True)
        with open(apr_path, "rb"):
            pass
    except OSError as exc:
        raise RuntimeError(f"cannot read input {apr_path} or create output directory {_output_dir}: {exc}") from exc
    main(valid_years=valid_years, debug_records=debug_records, verify_log=verify_log,
         dump_prefilter=dump_prefilter, disambiguation=disambiguation)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Repair, filter and deduplicate the HCD APR Table A2 export.")
    parser.add_argument("--input", type=Path, default=None, help="APR export CSV (default: <repo>/tablea2.csv)")
    parser.add_argument("--output", type=Path, default=_REPO_ROOT,
                        help="directory for the cleaned CSV, possible typos and cleaning summary")
    parser.add_argument("--debug-records", type=Path, default=None,
                        help="write every repaired record's fields as JSONL to this path")
    parser.add_argument("--verify-log", type=Path, help="write the per-change verification CSV")
    parser.add_argument("--dump-prefilter", type=Path, help="write the P1 frame with source row positions")
    parser.add_argument("--disambiguation", type=Path, help="use a different reviewed identity case file")
    args = parser.parse_args()
    run_repair(_REPO_ROOT, args.output, args.input, debug_records=args.debug_records,
               verify_log=args.verify_log, dump_prefilter=args.dump_prefilter, disambiguation=args.disambiguation)
