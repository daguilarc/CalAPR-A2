"""Chunked P2 validation of public and cleaned APR exports against the pinned HCD dictionary.

§10.1: This runner protects Diego, who publishes the cleaned CSV; it catches
malformed, missing, ungoverned, or dictionary-invalid values, and a clean synthetic
CSV is the positive state while a bad cell and a short row must fail.
"""

from __future__ import annotations

import argparse
import csv
import json
import time
from collections import Counter
from pathlib import Path
from typing import Any

import pandas as pd
import pandera.pandas as pa

from dictionary_schema import (DICTIONARY_PATH, VALID_YEARS, build_dictionary_schema,
                               export_codes_for, load_dictionary)


HERE = Path(__file__).resolve().parent
REPO = HERE.parent
DEFAULT_INPUTS = (REPO / "tablea2.csv", REPO / "tablea2_cleaned_parsefilter_repair.csv")
DEFAULT_REPORT = REPO / "data-cleanup" / "p2_validation_report.json"
CHUNK_ROWS = 100_000
SAMPLE_LIMIT = 5


class InputStructureError(ValueError):
    """CSV records do not match the observed export's header width or syntax."""


def _check_csv_structure(path: Path) -> tuple[list[str], int]:
    """Read with the standard new-export CSV dialect and reject every malformed record."""
    try:
        with path.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.reader(handle, strict=True)
            header = next(reader, None)
            if not header:
                raise InputStructureError("empty file or missing header")
            expected = len(header)
            count = 0
            for count, row in enumerate(reader, start=1):
                if len(row) != expected:
                    raise InputStructureError(
                        f"record {count + 1} has {len(row)} fields; header has {expected}"
                    )
            return header, count
    except (csv.Error, UnicodeError) as error:
        raise InputStructureError(str(error)) from error


def _failure_summary(error: pa.errors.SchemaErrors, year: int,
                     samples: dict[tuple[int, str, str], list[dict[str, Any]]]
                     ) -> Counter[tuple[str, str]]:
    counts: Counter[tuple[str, str]] = Counter()
    failures = error.failure_cases
    for _, failure in failures.iterrows():
        check = str(failure.get("check", "schema"))
        column = str(failure.get("column", "<dataframe>"))
        counts[(column, check)] += 1
        index = failure.get("index")
        sample = {
            "row": int(index) + 2 if pd.notna(index) else None,
            "year": year,
            "column": column,
            "rule": check,
            "value": None if pd.isna(failure.get("failure_case")) else str(failure.get("failure_case")),
        }
        key = (year, column, check)
        if len(samples.setdefault(key, [])) < SAMPLE_LIMIT:
            samples[key].append(sample)
    return counts


def validate_file(path: Path, chunk_rows: int = CHUNK_ROWS,
                  spec_path: Path = DICTIONARY_PATH) -> dict[str, Any]:
    """Validate one input stream, applying one annual schema only to that year's rows."""
    start = time.perf_counter()
    result: dict[str, Any] = {
        "path": str(path), "status": "failed", "rows": 0,
        "validated_rows": 0, "unvalidated_rows": 0, "years": {},
        "violations": [], "known_export_codes": [], "errors": [], "chunk_rows": chunk_rows,
        "dialect": "CSV comma delimiter, double-quote quoting, doubled quotes, UTF-8",
        "validation_source": "pinned HCD Table A2 data dictionary",
        "dictionary_source": str(spec_path),
    }
    reader = None
    try:
        if not path.is_file():
            raise FileNotFoundError(f"required input missing: {path}")
        header, structural_rows = _check_csv_structure(path)
        if "YEAR" not in header:
            raise InputStructureError("required YEAR column is missing")
        dictionary, source_hash = load_dictionary(spec_path)
        result["dictionary_source_sha256"] = source_hash
        governed = set(VALID_YEARS)
        counts: dict[int, dict[str, Any]] = {}
        samples: dict[tuple[int, str, str], list[dict[str, Any]]] = {}
        by_rule: Counter[tuple[int, str, str]] = Counter()
        export_code_counts: Counter[tuple[int, str, str]] = Counter()
        schemas = {}
        coverage = {}
        row_offset = 0
        reader = pd.read_csv(path, dtype=str, keep_default_na=False,
                             na_values=[], index_col=False, encoding="utf-8",
                             encoding_errors="strict", on_bad_lines="error",
                             chunksize=chunk_rows)
        for chunk in reader:
            if list(chunk.columns) != header:
                raise InputStructureError("parsed header differs from CSV structural header")
            year_values = pd.to_numeric(chunk["YEAR"], errors="coerce")
            invalid_year = year_values.isna() | (year_values % 1 != 0)
            if invalid_year.any():
                bad = [int(index) + 2 for index in chunk.index[invalid_year]][:SAMPLE_LIMIT]
                raise InputStructureError(f"missing or non-integral YEAR at CSV rows {bad}")
            chunk["YEAR"] = year_values.astype("int64")
            observed = sorted(set(int(value) for value in chunk["YEAR"].unique()))
            unknown = [year for year in observed if year not in governed]
            if unknown:
                raise InputStructureError(f"ungoverned reporting year(s): {unknown}")
            for year in observed:
                year_frame = chunk.loc[chunk["YEAR"] == year]
                stats = counts.setdefault(year, {"rows": 0, "violations": 0})
                stats["rows"] += len(year_frame)
                for column in header:
                    for code in export_codes_for(column, year):
                        count = int(year_frame[column].eq(code).sum())
                        if count:
                            export_code_counts[(year, column, code)] += count
                if year not in schemas:
                    schemas[year], coverage[year] = build_dictionary_schema(dictionary, header, year)
                    coverage[year]["dictionary_source_sha256"] = source_hash
                    coverage[year]["dictionary_source_sha256_embedded"] = dictionary.get("source_sha256")
                    coverage[year]["year"] = year
                    if not schemas[year].columns:
                        raise InputStructureError(f"year {year} has no substantive applicable dictionary checks")
                schema = schemas[year]
                try:
                    schema.validate(year_frame, lazy=True)
                    year_failures: Counter[tuple[str, str]] = Counter()
                except pa.errors.SchemaErrors as error:
                    year_failures = _failure_summary(error, year, samples)
                for (column, rule), number in year_failures.items():
                    by_rule[(year, column, rule)] += number
                    stats["violations"] += number
                stats["status"] = "failed" if stats["violations"] else "passed"
            result["rows"] += len(chunk)
            row_offset += len(chunk)
        if row_offset != structural_rows:
            raise InputStructureError(
                f"CSV parser yielded {row_offset} rows but structural reader found {structural_rows}"
            )
        result["years"] = {str(year): {**counts[year], "dictionary": coverage[year]} for year in sorted(counts)}
        result["validated_rows"] = sum(value["rows"] for value in counts.values())
        result["unvalidated_rows"] = 0
        result["violations"] = [
            {"year": year, "column": column, "rule": rule, "count": count,
             "examples": samples.get((year, column, rule), [])}
            for (year, column, rule), count in sorted(by_rule.items())
        ]
        result["known_export_codes"] = [
            {"year": year, "column": column, "value": value, "count": count}
            for (year, column, value), count in sorted(export_code_counts.items())
        ]
        result["status"] = "passed" if not result["violations"] else "failed"
    except Exception as error:
        result["errors"].append(f"{type(error).__name__}: {error}")
    finally:
        if reader is not None:
            reader.close()
        result["elapsed_seconds"] = round(time.perf_counter() - start, 3)
    return result


def validate_inputs(inputs: tuple[Path, ...], report_path: Path,
                    chunk_rows: int = CHUNK_ROWS) -> tuple[dict[str, Any], int]:
    report = {"status": "passed", "inputs": []}
    for path in inputs:
        item = validate_file(path, chunk_rows=chunk_rows)
        report["inputs"].append(item)
        if item["status"] != "passed":
            report["status"] = "failed"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return report, 0 if report["status"] == "passed" else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, action="append", help="CSV to validate (repeatable)")
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--chunk-rows", type=int, default=CHUNK_ROWS)
    args = parser.parse_args(argv)
    if args.chunk_rows <= 0:
        parser.error("--chunk-rows must be positive")
    report, status = validate_inputs(tuple(args.input or DEFAULT_INPUTS), args.report, args.chunk_rows)
    print(json.dumps(report, indent=2, sort_keys=True))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
