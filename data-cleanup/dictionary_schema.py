"""Dictionary-derived Pandera schemas for published Table A2 CSV values."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from pathlib import Path
from typing import Any

import pandera.pandas as pa
from pandera.pandas import Check, Column, DataFrameSchema

HERE = Path(__file__).resolve().parent
DICTIONARY_PATH = HERE / "reference" / "tablea2_data_dictionary.json"
VALID_YEARS = tuple(range(2018, 2026))
_ABSENT = {"", "NULL"}  # Preserve dictionary_check.py's observed absent-cell convention.

# Human ruling: Diego approved these eight clear dictionary categories for
# active validation. The per-field syntax is deliberate, so prose and mixed-era
# lists cannot become checks through generic parsing. CSV spellings/sentinels
# below follow tablea2_parsefilter_repair.py and template_spec.json.
CATEGORY_SYNTAX = {
    "UNIT_CAT": "colon_key",
    "TENURE": "equals_key",
    "HISTORIC_SITES": "comma_list",
    "INFILL_UNITS": "equals_key",
    "DEM_OR_DES_UNITS": "literal_items",
    "DEM_DES_UNITS_OWN_RENT": "equals_key",
    "DENSITY_BONUS_INCENTIVES": "comma_list",
    "DENSITY_BONUS_RECEIVE_REDUCTION": "comma_list",
}
# Exact, field-specific export spellings. `None` means all governed years;
# year sets are observed coverage, not semantic interpretations.
CSV_EXPORT_CODES = {
    "INFILL_UNITS": {None: {"0"}},  # blank form cell publishes as zero per template_spec evidence
    "DEM_OR_DES_UNITS": {None: {"0"}},  # documented published-CSV zero sentinel
    "DEM_DES_UNITS_OWN_RENT": {None: {"0"}},
    "HISTORIC_SITES": {frozenset(range(2018, 2025)): {"0"}},
}
CSV_CATEGORY_COMPATIBILITY = {
    "TENURE": {"Owner", "Renter"},  # FORM_TO_CSV_TENURE published vocabulary
    "DEM_DES_UNITS_OWN_RENT": {"Owner", "Renter"},
}
AMBIGUOUS_LIST_FIELDS = ("APPROVE_SB35", "FIN_ASSIST_NAME", "DR_TYPE", "NO_FA_DR")
CATEGORY_MULTISELECT_FIELDS = {"DENSITY_BONUS_INCENTIVES"}


def load_dictionary(path: Path = DICTIONARY_PATH) -> tuple[dict[str, Any], str]:
    raw = path.read_bytes()
    return json.loads(raw), hashlib.sha256(raw).hexdigest()


def _normalize(value: str) -> str:
    return re.sub(r"[–—]", "-", value).strip(' []"').casefold()


def _listed_values(field: dict[str, Any], syntax: str) -> set[str]:
    values: set[str] = set()
    for item in field.get("valid_values", []):
        if syntax == "colon_key":
            values.add(item.split(":", 1)[0].strip())
        elif syntax == "equals_key":
            values.add(item.split("=", 1)[0].strip())
        elif syntax == "comma_list":
            values.update(value.strip() for value in item.split(",") if value.strip())
        elif syntax == "literal_items":
            values.add(item.strip())
        else:
            raise ValueError(f"unsupported allowlisted category syntax: {syntax}")
    return values


def export_codes_for(name: str, year: int) -> set[str]:
    codes = set()
    for years, values in CSV_EXPORT_CODES.get(name, {}).items():
        if years is None or year in years:
            codes.update(values)
    return codes


def build_dictionary_schema(dictionary: dict[str, Any], header: list[str], year: int | None = None) -> tuple[DataFrameSchema, dict[str, Any]]:
    fields = {entry["name"]: entry for entry in dictionary["fields"]}
    applicable = sorted(set(fields) & set(header))
    absent = sorted(set(fields) - set(header))
    columns = {}
    applied: list[str] = []
    skipped: dict[str, str] = {}
    for name in applicable:
        entry = fields[name]
        if name == "YEAR":
            applied.append(name)  # Integral YEAR checked before annual grouping.
            continue
        kind = entry["type"]
        checks = []
        if kind in ("Int", "Init"):
            checks = [Check(lambda s: _is_absent(s) | s.astype(str).str.strip().str.fullmatch(r"[+-]?\d+"), name="dictionary integer")]
        elif kind == "Float":
            checks = [Check(lambda s: _is_absent(s) | s.astype(str).str.strip().str.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"), name="dictionary float")]
        elif kind == "Date":
            checks = [Check(lambda s: _is_absent(s) | s.astype(str).str.strip().map(_valid_date), name="dictionary calendar date")]
        if name == "SCORE":
            lower, upper = _score_bounds(entry)
            checks.append(Check(lambda s, lower=lower, upper=upper: _is_absent(s) | s.astype(str).str.strip().map(lambda value: _score_range(value, lower, upper)), name=f"dictionary range {lower:g}-{upper:g}"))
        if name in CATEGORY_SYNTAX:
            allowed = _listed_values(entry, CATEGORY_SYNTAX[name])
            allowed.update(CSV_CATEGORY_COMPATIBILITY.get(name, ()))
            normalized = {_normalize(value) for value in allowed}
            exact_export_codes = export_codes_for(name, year) if year is not None else set()
            if name in CATEGORY_MULTISELECT_FIELDS:
                checks.append(Check(lambda s, allowed=normalized: _is_absent(s) | s.astype(str).str.split(",").map(lambda atoms: bool(atoms) and all(_normalize(atom) in allowed for atom in atoms)), name="dictionary category atoms"))
            else:
                checks.append(Check(lambda s, allowed=normalized, codes=exact_export_codes: _is_absent(s) | s.astype(str).str.strip().map(_normalize).isin(allowed) | s.isin(codes), name="dictionary category"))
        if checks:
            columns[name] = Column(str, checks=checks, nullable=True, required=True, coerce=False)
            applied.append(name)
        elif entry.get("valid_values"):
            skipped[name] = "dictionary values are prose, era-dependent, or multi-select; no unambiguous CSV rule"
    return DataFrameSchema(columns, strict=False, coerce=False), {
        "applicable_fields": applicable,
        "absent_fields": absent,
        "validated_fields": applied,
        "skipped_fields": skipped,
        "unvalidated_applicable_fields": sorted(set(applicable) - set(applied)),
        "runner_checked_fields": {"YEAR": "integral reporting year checked before annual grouping"} if "YEAR" in applicable else {},
    }


def _is_absent(series):
    return series.astype(str).str.strip().isin(_ABSENT)


def _valid_date(value: str) -> bool:
    formats = ((r"\d{4}-\d{2}-\d{2}", "%Y-%m-%d"),
               (r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", "%Y-%m-%d %H:%M:%S"),
               (r"\d{1,2}/\d{1,2}/\d{4}", "%m/%d/%Y"))
    for pattern, fmt in formats:
        if not re.fullmatch(pattern, value):
            continue
        try:
            dt.datetime.strptime(value, fmt)
            return True
        except ValueError:
            pass
    return False


def _score_bounds(entry: dict[str, Any]) -> tuple[float, float]:
    ranges = [re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*-\s*(-?\d+(?:\.\d+)?)\s*", value)
              for value in entry.get("valid_values", [])]
    ranges = [match for match in ranges if match]
    if len(ranges) != 1:
        raise ValueError("SCORE dictionary must declare exactly one numeric range")
    lower, upper = map(float, ranges[0].groups())
    if lower > upper:
        raise ValueError("SCORE dictionary range is reversed")
    return lower, upper


def _score_range(value: str, lower: float, upper: float) -> bool:
    try:
        number = float(value)
        return lower <= number <= upper
    except ValueError:
        return False
