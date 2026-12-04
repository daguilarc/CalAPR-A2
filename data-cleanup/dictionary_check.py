#!/usr/bin/env python3
"""Report where an APR export and the validator disagree with HCD's Table A2 data dictionary.

Reader: Diego, when a new HCD export or form arrives. It reports, and has no pass or fail.
Usage: python3 data-cleanup/dictionary_check.py [--input tablea2.csv]
Reports: (1) names, (2) declared type against the measured parse, (3) valid values against the values
observed per year, (4) the validator's list rules (template_spec.json) against the dictionary's valid values.
The reference is reference/tablea2_data_dictionary.json (made by reference/parse_data_dictionary.py).
"""
import argparse
import json
import re
from collections import Counter
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
DICTIONARY = HERE / "reference" / "tablea2_data_dictionary.json"
SPEC = HERE / "template_spec.json"
_ABSENT = {"", "NULL"}
_TYPE_CHECKS = {  # declared type -> pattern of a well-formed cell ("Init" is the dictionary's typo for Int)
    "Int": r"-?\d+", "Init": r"-?\d+", "Float": r"-?\d+(\.\d+)?",
    "Date": r"\d{4}-\d{2}-\d{2}( \d{2}:\d{2}:\d{2})?|\d{1,2}/\d{1,2}/\d{4}",
}


def valid_keys(lines):
    """The values a dictionary 'Valid Values' cell lists: the text before ':' or '=' on each line, or the
    comma-separated items of a plain line. A cell with no list ('Optional', a numeric range) gives None."""
    keys = []
    for line in lines:
        if re.fullmatch(r"Optional|[\d.]+\s*-\s*[\d.]+", line):
            return None
        match = re.match(r"(.+?)\s*[:=]\s", line + " ")
        keys.extend([match.group(1)] if match else [k.strip() for k in line.split(",") if k.strip()])
    return keys or None


def normalize(value):
    return re.sub(r"[–—]", "-", value).strip(' []"').casefold()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=HERE.parent / "tablea2.csv")
    path = parser.parse_args().input
    fields = {f["name"]: f for f in json.loads(DICTIONARY.read_text(encoding="utf-8"))["fields"]}
    header = pd.read_csv(path, nrows=0).columns.tolist()

    print("== 1. names")
    print("in the export, not in the dictionary:", sorted(set(header) - set(fields)))
    print("in the dictionary, not in the export (typos or retired):", sorted(set(fields) - set(header)))

    typed = {c: _TYPE_CHECKS[fields[c]["type"]] for c in header if c in fields and fields[c]["type"] in _TYPE_CHECKS}
    keyed = {c: valid_keys(fields[c]["valid_values"]) for c in header if c in fields}
    keyed = {c: k for c, k in keyed.items() if k}
    bad_type, observed = Counter(), {c: Counter() for c in keyed}
    for chunk in pd.read_csv(path, usecols=sorted({*typed, *keyed, "YEAR"}), dtype="string[pyarrow]",
                             keep_default_na=False, na_values=[], chunksize=100_000):
        for col, pattern in typed.items():
            cells = chunk[col][~chunk[col].isin(_ABSENT)]
            bad_type[col] += int((~cells.str.fullmatch(pattern)).sum())
        for col in keyed:
            counts = chunk.groupby([chunk["YEAR"], chunk[col]]).size()
            for (year, value), n in counts.items():
                observed[col][(year, value)] += n

    print("== 2. declared type against the measured parse (cells that do not parse as the type)")
    for col, n in sorted(bad_type.items()):
        if n:
            print(f"  {col} ({fields[col]['type']}): {n}")
    print("== 3. valid values against observed values (by year; blank and NULL ignored)")
    for col, keys in keyed.items():
        allowed = {normalize(k) for k in keys}
        outside = {(y, v): n for (y, v), n in observed[col].items() if v not in _ABSENT and normalize(v) not in allowed}
        if outside:
            by_value = Counter()
            for (year, value), n in outside.items():
                by_value[value] += n
            top = dict(by_value.most_common(6))
            print(f"  {col}: {len(keys)} dictionary values; {len(by_value)} distinct outside them, "
                  f"{sum(by_value.values())} cells; most common: {top}")
    print("== 4. validator list rules against the dictionary's valid values")
    for rule in json.loads(SPEC.read_text(encoding="utf-8"))["rules"]:
        col = rule.get("apr_column")
        if rule.get("type") == "list" and col in keyed:
            rule_values = {normalize(v) for v in rule["formula1"].strip('"').split(",")}
            allowed = {normalize(k) for k in keyed[col]}
            if rule_values != allowed:
                print(f"  {col}: validator only {sorted(rule_values - allowed)}; dictionary only {sorted(allowed - rule_values)}")


if __name__ == "__main__":
    main()
