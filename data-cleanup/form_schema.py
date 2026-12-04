"""Form-derived Pandera schemas for annual Table A2 CSV data.

The canonical ``template_spec.json`` is the extraction output.  This module
retains the workbook that supplied each rule, refuses to choose between
same-year differences, and exposes CSV vocabulary adaptations separately
from source-form constraints.

§10.1 controls in this module protect Diego, who publishes the cleaned CSV:
the workbook-row control catches a source template whose own entered data
would not satisfy its extracted rules; its positive state is zero violations
for every listed workbook.  The synthetic negative controls mutate one value
per supported rule kind and require a schema failure.
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pandera.pandas as pa
from pandera.pandas import Check, Column, DataFrameSchema
from tablea2_parsefilter_repair import FORM_TO_CSV_TENURE


HERE = Path(__file__).resolve().parent
SPEC_PATH = HERE / "template_spec.json"
WORKBOOK_DIR = HERE
EXCEL_EPOCH = datetime(1899, 12, 30)
BLANK_STRINGS = frozenset(("", "nan", "none"))

# Judgment: Diego approved the published-CSV compatibility mapping; the
# 2026-11-19 remeasurement and 2026-11-18 demolition ruling are recorded in
# template_spec.json. These are output-vocabulary adaptations, not form rules.
CSV_ZERO_IS_BLANK_COLUMNS = frozenset(("INFILL_UNITS",))
CSV_ZERO_ALLOWED_COLUMNS = frozenset(("DEM_OR_DES_UNITS", "DEM_DES_UNITS_OWN_RENT"))


class GoverningRuleConflict(ValueError):
    """Raised when same-year sources do not assert identical column rules."""


@dataclass(frozen=True)
class YearRules:
    year: int
    rules: dict[str, dict[str, Any]]
    provenance: dict[str, tuple[str, ...]]


def _rule_signature(rule: dict[str, Any]) -> tuple[Any, ...]:
    """Compare the constraints actually applied to a CSV column."""
    custom = json.dumps(rule.get("custom"), sort_keys=True, separators=(",", ":"))
    return (rule["type"], rule.get("formula1"), rule.get("formula2"),
            rule.get("operator"), rule.get("interpreted_operator"),
            bool(rule.get("multi_select")), custom)


def _source_rules(spec: dict[str, Any], year: int) -> tuple[dict[str, dict[str, list[dict[str, Any]]]], list[str]]:
    workbooks = [w for w in spec["workbooks"] if w["reporting_year"] == year]
    by_workbook: dict[str, dict[str, list[dict[str, Any]]]] = {
        w["workbook"]: {} for w in workbooks
    }
    for rule in spec["rules"]:
        if year not in rule.get("years", ()):
            continue
        for workbook in rule.get("templates", ()):
            if workbook in by_workbook:
                by_workbook[workbook].setdefault(rule["apr_column"], []).append(rule)
    return by_workbook, [w["workbook"] for w in workbooks]


def resolve_year(spec: dict[str, Any], year: int) -> YearRules:
    """Reject conflicting sources; Diego would otherwise apply an unsupported annual rule."""
    by_workbook, sources = _source_rules(spec, year)
    if not sources:
        raise KeyError(f"No form-derived source is assigned to {year}")
    columns = sorted({c for source_map in by_workbook.values() for c in source_map})
    conflicts: list[str] = []
    resolved: dict[str, dict[str, Any]] = {}
    provenance: dict[str, tuple[str, ...]] = {}
    for column in columns:
        signatures: dict[tuple[Any, ...] | None, list[str]] = {}
        for workbook in sources:
            rules = by_workbook[workbook].get(column, [])
            # Multiple constraints for one column in a source are not merged;
            # they remain a distinct, explicit conflict requiring judgment.
            sigs = tuple(sorted((_rule_signature(rule) for rule in rules), key=repr))
            signature: tuple[Any, ...] | None = sigs[0] if len(sigs) == 1 else ("MULTIPLE", *sigs) if sigs else None
            signatures.setdefault(signature, []).append(workbook)
        if len(signatures) != 1:
            details = "; ".join(
                f"{', '.join(workbooks)} => {signature!r}"
                for signature, workbooks in signatures.items()
            )
            conflicts.append(f"{column}: {details}")
            continue
        signature, asserting_sources = next(iter(signatures.items()))
        if signature is None:
            continue
        # All source rules have the same signature; retain the full set of
        # workbook names on the chosen rule for traceability.
        first = by_workbook[asserting_sources[0]][column][0]
        resolved[column] = first
        provenance[column] = tuple(asserting_sources)
    if conflicts:
        raise GoverningRuleConflict(
            f"{year} has unresolved same-year rule differences:\n  "
            + "\n  ".join(conflicts)
        )
    return YearRules(year, resolved, provenance)


def _is_blank(value: Any) -> bool:
    if value is None or pd.isna(value):
        return True
    return isinstance(value, str) and value.strip().lower() in BLANK_STRINGS


def _number(value: Any) -> float | None:
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _list_items(formula: str) -> list[str]:
    text = str(formula or "").strip()
    if text.startswith("["):
        parsed = json.loads(text)
        return [str(item) for item in parsed]
    if len(text) >= 2 and text[0] == text[-1] == '"':
        text = text[1:-1]
    return [item.strip() for item in text.split(",")]


def _cell_valid(value: Any, rule: dict[str, Any], vocabulary: str) -> bool:
    if _is_blank(value):
        return True
    text = str(value).strip()
    column = rule["apr_column"]
    if vocabulary == "csv" and column in CSV_ZERO_IS_BLANK_COLUMNS and text == "0":
        return True
    rule_type = rule["type"]
    if rule_type == "list":
        allowed = _list_items(rule.get("formula1", ""))
        if vocabulary == "csv" and column == "TENURE":
            allowed = [FORM_TO_CSV_TENURE.get(item, item) for item in allowed]
        if vocabulary == "csv" and column in CSV_ZERO_ALLOWED_COLUMNS:
            allowed.append("0")
        values = [text]
        if rule.get("multi_select"):
            values = [piece.strip() for piece in re.split(r"[,;]", text)]
        return bool(values) and all(value in allowed for value in values)
    if rule_type in ("whole", "decimal"):
        number = _number(text)
        if number is None or (rule_type == "whole" and not number.is_integer()):
            return False
        lower, upper = _number(rule.get("formula1")), _number(rule.get("formula2"))
        op = rule.get("interpreted_operator")
        if op == "between":
            return lower is not None and upper is not None and lower <= number <= upper
        if op == ">=":
            return lower is not None and number >= lower
        if op == "<=":
            return lower is not None and number <= lower
        return False
    if rule_type == "date":
        lower, upper = _number(rule.get("formula1")), _number(rule.get("formula2"))
        try:
            parsed = pd.to_datetime(text, format="mixed", errors="raise")
            serial = (parsed.to_pydatetime() - EXCEL_EPOCH).total_seconds() / 86400
        except (ValueError, TypeError, OverflowError):
            return False
        return lower is not None and upper is not None and lower <= serial <= upper
    raise ValueError(f"Unsupported canonical rule type {rule_type!r}")


def _cell_check(rule: dict[str, Any], vocabulary: str):
    def check(series: pd.Series) -> pd.Series:
        if rule["type"] == "custom":
            # Custom xLow rules depend on peer columns; schema-level checks
            # below supply those values without changing the canonical rule.
            return series.map(lambda value: _is_blank(value) or _number(value) is not None)
        return series.map(lambda value: _cell_valid(value, rule, vocabulary))
    return Check(check, error=f"{rule['apr_column']} violates {rule['type']} form rule")


def build_year_schema(year_rules: YearRules, vocabulary: str = "csv") -> DataFrameSchema:
    """Build a non-coercing schema so Diego can detect invalid CSV field values."""
    if vocabulary not in ("csv", "form"):
        raise ValueError("vocabulary must be 'csv' or 'form'")
    columns = {
        name: Column(checks=_cell_check(rule, vocabulary), nullable=True, required=True)
        for name, rule in year_rules.rules.items()
    }
    frame_checks = []
    for name, rule in year_rules.rules.items():
        if rule["type"] != "custom":
            continue
        custom = rule.get("custom", {})
        references = custom.get("reference_apr_columns", ())
        for peer_column in (column for pair in references for column in pair):
            columns.setdefault(peer_column, Column(nullable=True, required=True))
        def check_custom(frame: pd.DataFrame, target=name, pairs=references) -> pd.Series:
            if any(column not in frame.columns for pair in pairs for column in pair):
                return pd.Series(False, index=frame.index)
            def valid(row: pd.Series) -> bool:
                value = row[target]
                if _is_blank(value):
                    return True
                number = _number(value)
                sums = [sum(_number(row[col]) or 0 for col in pair) for pair in pairs]
                return number is not None and len(sums) == 3 and any(number <= total for total in sums)
            return frame.apply(valid, axis=1)
        frame_checks.append(Check(check_custom, error=f"{name} violates the extracted pair-sum rule"))
    return DataFrameSchema(columns, checks=frame_checks, strict=False, coerce=False)


def schemas_by_year(spec_path: Path = SPEC_PATH, vocabulary: str = "csv") -> dict[int, tuple[YearRules, DataFrameSchema]]:
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    years = sorted({record["reporting_year"] for record in spec["workbooks"]})
    result = {}
    for year in years:
        rules = resolve_year(spec, year)
        result[year] = (rules, build_year_schema(rules, vocabulary))
    return result


def _workbook_data_frame(workbook_path: Path, workbook_record: dict[str, Any], spec: dict[str, Any]) -> pd.DataFrame:
    """Read non-empty rows under the extracted A2 header row for one source."""
    rules = [r for r in spec["rules"] if workbook_path.name in r.get("templates", ())]
    header_to_column: dict[str, str] = {}
    for rule in rules:
        for header in rule.get("a2_headers", ()):
            header_to_column[header] = rule["apr_column"]
    raw = pd.read_excel(workbook_path, sheet_name="Table A2", header=None, dtype=object,
                        engine="openpyxl")
    header_row = int(workbook_record["header_row"]) - 1
    headers = [str(value).strip() if not pd.isna(value) else "" for value in raw.iloc[header_row].tolist()]
    indexes = {header_to_column[header]: index for index, header in enumerate(headers)
               if header in header_to_column}
    if not indexes:
        raise ValueError(f"No canonical A2 headers found in {workbook_path.name} row {header_row + 1}")
    marker = "Summary Row: Start Data Entry Below"
    start_rows = [index for index, row in enumerate(raw.itertuples(index=False, name=None))
                  if any(isinstance(value, str) and value.strip() == marker for value in row)]
    if len(start_rows) != 1:
        raise ValueError(f"Expected one {marker!r} marker in {workbook_path.name}; found {len(start_rows)}")
    values = raw.iloc[start_rows[0] + 1:, list(indexes.values())].copy()
    values.columns = list(indexes)
    values = values.dropna(how="all")
    return values


def workbook_controls(spec_path: Path = SPEC_PATH) -> dict[str, dict[str, int]]:
    """Catch malformed entered values before Diego trusts a form-derived schema."""
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    counts = {}
    for record in spec["workbooks"]:
        year = int(record["reporting_year"])
        year_rules = resolve_year(spec, year)
        workbook_path = WORKBOOK_DIR / record["workbook"]
        if not workbook_path.exists():
            workbook_path = WORKBOOK_DIR / "forms" / record["workbook"]
        frame = _workbook_data_frame(workbook_path, record, spec)
        # Workbook rows use source form values; `INFILL_UNITS` form "0" does
        # not gain its published-CSV blank interpretation here.
        build_year_schema(year_rules, vocabulary="form").validate(frame, lazy=True)
        counts[record["workbook"]] = {"rows": len(frame), "violations": 0}
    return counts


def negative_controls(spec_path: Path = SPEC_PATH) -> dict[str, str]:
    """Prove Diego's form rules reject bad list, numeric, date and custom cells."""
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    representatives = {}
    for rule in spec["rules"]:
        representatives.setdefault(rule["type"], rule)
    failures = {}
    for rule_type, rule in representatives.items():
        source = next(record for record in spec["workbooks"]
                      if record["workbook"] in rule.get("templates", ()))
        year_rules = resolve_year(spec, int(source["reporting_year"]))
        schema = build_year_schema(year_rules)
        frame = pd.DataFrame({column: [""] for column in schema.columns})
        column = rule["apr_column"]
        if rule_type == "custom":
            # The target 1 exceeds all three empty peer-pair sums (0), so this
            # specifically exercises the formula relationship, not parsing.
            frame[column] = ["1"]
        else:
            frame[column] = ["__INVALID_CONTROL_VALUE__"]
        try:
            schema.validate(frame, lazy=True)
        except pa.errors.SchemaErrors:
            failures[rule_type] = "rejected"
        else:
            raise AssertionError(f"negative control did not fail for {rule_type} / {column}")
    return failures


def conflict_control(spec_path: Path = SPEC_PATH) -> str:
    """Prove a source difference cannot produce a schema Diego might publish against."""
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    changed = copy.deepcopy(spec)
    year = 2022
    source_names = [record["workbook"] for record in changed["workbooks"]
                    if record["reporting_year"] == year]
    rule = next(rule for rule in changed["rules"]
                if year in rule.get("years", ())
                and all(name in rule.get("templates", ()) for name in source_names))
    shared_sources = [name for name in source_names if name in rule["templates"]]
    rule["templates"] = [name for name in rule["templates"] if name != shared_sources[-1]]
    conflicting_rule = copy.deepcopy(rule)
    conflicting_rule["templates"] = [shared_sources[-1]]
    conflicting_rule["formula1"] = str(float(conflicting_rule["formula1"]) + 1)
    changed["rules"].append(conflicting_rule)
    try:
        resolve_year(changed, year)
    except GoverningRuleConflict as error:
        details = str(error)
        if conflicting_rule["apr_column"] not in details or shared_sources[-1] not in details:
            raise AssertionError("conflict failure omitted its column or source provenance")
        return "rejected with column and source details"
    raise AssertionError("same-year conflict control unexpectedly resolved")


def missing_reference_control(spec_path: Path = SPEC_PATH) -> str:
    """Prove a dropped xLow peer cannot be treated as a zero-valued input."""
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    year_rules = resolve_year(spec, 2023)
    schema = build_year_schema(year_rules)
    custom_rule = next(rule for rule in year_rules.rules.values() if rule["type"] == "custom")
    missing_column = custom_rule["custom"]["reference_apr_columns"][0][0]
    frame = pd.DataFrame({column: [""] for column in schema.columns if column != missing_column})
    try:
        schema.validate(frame, lazy=True)
    except pa.errors.SchemaErrors as error:
        details = error.failure_cases.to_string(index=False)
        if missing_column not in details:
            raise AssertionError(f"missing-peer failure omitted {missing_column}: {details}")
        return f"rejected missing peer {missing_column}"
    raise AssertionError(f"schema accepted an omitted custom-rule peer {missing_column}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workbook-controls", action="store_true",
                        help="validate each listed form workbook's own populated rows")
    parser.add_argument("--negative-controls", action="store_true",
                        help="require bad values to fail for every extracted rule kind")
    parser.add_argument("--conflict-control", action="store_true",
                        help="require a synthetic same-year source disagreement to block schema choice")
    parser.add_argument("--missing-reference-control", action="store_true",
                        help="require an omitted custom-rule reference column to fail")
    args = parser.parse_args()
    spec = json.loads(SPEC_PATH.read_text(encoding="utf-8"))
    for year in sorted({w["reporting_year"] for w in spec["workbooks"]}):
        try:
            resolved = resolve_year(spec, year)
        except GoverningRuleConflict as error:
            print(error)
            return 2
        print(f"{year}: {len(resolved.rules)} rules; sources={','.join(resolved.provenance[next(iter(resolved.provenance))]) if resolved.provenance else 'none'}")
    print("2018: UNVALIDATED (no governing form assigned in canonical sources)")
    if args.workbook_controls:
        print("workbook controls:", json.dumps(workbook_controls(), sort_keys=True))
    if args.negative_controls:
        print("negative controls:", json.dumps(negative_controls(), sort_keys=True))
    if args.conflict_control:
        print("conflict control:", conflict_control())
    if args.missing_reference_control:
        print("missing-reference control:", missing_reference_control())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
