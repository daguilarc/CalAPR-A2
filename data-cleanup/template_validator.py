#!/usr/bin/env python3
"""Extract and merge HCD Table A2 workbook rules into canonical JSON.

The HCD `.xlsm` templates carry rules in standard validations and x14 XML
extensions. This module extracts workbook provenance, rule geometry, list
values, and the form-to-CSV column mapping. `build_canonical` merges equivalent
rules while retaining source workbook and reporting year. Pandera validation
lives in `form_schema.py`; this module's CLI rebuilds or compares the canonical
extraction artifact only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import zipfile
from collections import Counter
from datetime import date, datetime
from pathlib import Path

import openpyxl
import pandas as pd
from openpyxl.utils import get_column_letter, column_index_from_string

THIS_DIR = Path(__file__).resolve().parent
SHEET = "Table A2"
DATA_END = 1000
SHEET_LAST_ROW = 1048576  # Excel's maximum row
NO_HEADER_REASON = "column has no header in this template"
MAX_RESOLVED = 200
START_SHEET = "Start Here"
FORM_REPORTING_YEARS: dict[str, int] = {"hcd-apr-form-cy2018-2025.xlsm": 2025}


def _repair_module():
    """The repair script, imported (never re-declared): the single source of
    the form->CSV mapping and of FORM_TO_CSV_TENURE."""
    if str(THIS_DIR) not in sys.path:
        sys.path.insert(0, str(THIS_DIR))
    import tablea2_parsefilter_repair as repair  # noqa: PLC0415
    return repair


# Form date columns -> CSV date columns: equal on 194/196, 1,732/1,732 and
# 1,441/1,441 matched cells (the 2 others are blank in the CSV; no other CSV
# column agrees on any cell). Single source: the repair script, which also
# copies these dates into recovered rows.
A2_DATE_TO_APR_COLUMNS = dict(_repair_module().XLSM_TO_APR_DATE)
ASSUMPTIONS = {
    "single_formula_numeric_date": "canonical operator metadata defaults to >= when Excel omits the operator",
    "csv_vocabulary": ("measured 2026-11-19 from 2,733 workbook/CSV matches: "
                       "TENURE O->Owner (2,343), R->Renter (390), no exceptions; "
                       "17/17 blank INFILL_UNITS form cells publish as '0' and "
                       "0/2,716 nonblank Y/N cells do; the repair script owns "
                       "the tenure mapping and form_schema.py declares CSV adaptations"),
    "demolition_columns_zero": ("HCD's published CSV shows '0' in "
                                "DEM_OR_DES_UNITS and DEM_DES_UNITS_OWN_RENT "
                                "in every matched row where the form had an "
                                "entry (remeasured 2026-11-19: 47/47, 35/35); "
                                "the repair script rebuilds the form values "
                                "('Demolished'/'Destroyed'; 'O'/'R')"),
    "date_mapping": ("A2_5_Date/A2_8_Date/A2_10_Date -> ENT_APPROVE_DT1/"
                     "BP_ISSUE_DT1/CO_ISSUE_DT1 from the repair script's "
                     "XLSM_TO_APR_DATE mapping; matched dates agree on "
                     "194/196, 1,732/1,732 and 1,441/1,441 cells, with the "
                     "other two blank in the CSV; workbook datetimes render "
                     "as YYYY-MM-DD"),
    "data_area": "rows data_start..data_end; data_start follows the 'Start Data Entry Below' sentinel and data_end precedes the overflow block; headerless-column rules remain visible as unenforced extraction records",
    "first_rule_wins": ("Excel applies the first rule in file order where "
                        "rules overlap; fully covered later rules are marked "
                        "shadowed, while partial overlaps are retained with "
                        "partial_overlap=true"),
    "multi_select": ("the canonical spec records the macro-derived "
                     "multi_select flag on list rules"),
    "unenforced_listing": ("template strips, overflow rows, shadowed rules, "
                           "headerless or unmapped columns, unsupported "
                           "operators, changed custom formulas and unresolved "
                           "references remain visible in 'unenforced'"),
    "custom_xlow": ("the known 2023+ A2_13_xLow formula is recognized only "
                    "when its normalized formula and referenced headers "
                    "match the extracted form"),
}

# The one custom validation carried by the 2023+ templates (main validations,
# sqref anchored at the first data row): extra-low-income units on a row must
# be numeric and fit within at least one of the three low-income stage pairs.
# Stored whitespace-normalized; comparison strips all whitespace.
KNOWN_XLOW_CUSTOM_FORMULA = (
    "AND(ISNUMBER(AI13),OR(AI13<=SUM(Z13:AA13),"
    "AI13<=SUM(Q13:R13),AI13<=SUM(H13:I13)))"
)
_CELL = r"[A-Z]{1,3}\d+"
_COL = r"[A-Z]{1,3}"
_KNOWN_CUSTOM_RE = re.compile(
    rf"^AND\(ISNUMBER\(({_CELL})\),OR\("
    rf"\1<=SUM\({_COL}\d+:({_COL})\d+\),"
    rf"\1<=SUM\({_COL}\d+:({_COL})\d+\),"
    rf"\1<=SUM\({_COL}\d+:({_COL})\d+\)\)\)$")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _data_start(ws, header_row: int) -> int:
    for row in range(1, header_row + 8):
        for col in range(1, min(ws.max_column, 12) + 1):
            v = ws.cell(row=row, column=col).value
            if isinstance(v, str) and "start data entry below" in v.lower():
                return row + 1
    return header_row + 1


def _data_end(ws, data_start: int) -> int:
    """Last data row. Every template ends its data area with an overflow block:
    ranges that start just past the data area and run to the sheet's last row
    (row 1001 in most templates, 2497 in Irvine2022, 662 in Hesperia2024).
    The most common start row among those ranges, minus one, is the data end.
    Only ranges starting after data_start vote, so ranges that begin at the
    data start and reach the sheet end (2019-2022 templates, e.g.
    H13:N1048576) do not vote at all. A data rule that starts lower and runs
    to the sheet end does vote (Hesperia2022 AG18:AG1048576) and is outvoted
    by the overflow block (7 to 1). A tie would be decided by first-seen order
    (Counter ordering), which no shipped template hits."""
    starts = Counter(r.min_row for dv in ws.data_validations.dataValidation
                     if dv.type for r in dv.sqref.ranges
                     if r.max_row == SHEET_LAST_ROW and r.min_row > data_start)
    return starts.most_common(1)[0][0] - 1 if starts else min(ws.max_row, DATA_END)


def _ovba_decompress(buf: bytes, i: int) -> bytes:
    """MS-OVBA 2.4.1 decompression of the container starting at buf[i]."""
    out = bytearray()
    i += 1  # signature byte 0x01
    while i + 2 <= len(buf):
        hdr = int.from_bytes(buf[i:i + 2], "little")
        size, compressed = (hdr & 0x0FFF) + 3, hdr & 0x8000
        chunk, i, start = buf[i + 2:i + size], i + size, len(out)
        if not compressed:
            out += chunk[:4096]
            continue
        j = 0
        while j < len(chunk):
            flags, j = chunk[j], j + 1
            for bit in range(8):
                if j >= len(chunk):
                    break
                if not (flags >> bit) & 1:
                    out.append(chunk[j])
                    j += 1
                    continue
                tok, j = int.from_bytes(chunk[j:j + 2], "little"), j + 2
                bc = max((len(out) - start - 1).bit_length(), 4)
                length, off = (tok & (0xFFFF >> bc)) + 3, (tok >> (16 - bc)) + 1
                for _ in range(length):
                    out.append(out[-off])
    return bytes(out)


def _ole_streams(d: bytes) -> dict:
    """Name -> bytes for every stream in an OLE compound file (vbaProject.bin)."""
    ss = 1 << int.from_bytes(d[30:32], "little")
    mss = 1 << int.from_bytes(d[32:34], "little")
    nfat, dirstart = (int.from_bytes(d[o:o + 4], "little") for o in (44, 48))
    cutoff, minifat_start, _, difat_start, ndifat = (
        int.from_bytes(d[o:o + 4], "little") for o in (56, 60, 64, 68, 72))
    sec = lambda n: d[512 + n * ss: 512 + (n + 1) * ss]
    words = lambda b: [int.from_bytes(b[k:k + 4], "little") for k in range(0, len(b), 4)]
    difat, n = words(d[76:512]), difat_start
    for _ in range(ndifat):
        s = sec(n)
        difat += words(s[:-4])
        n = int.from_bytes(s[-4:], "little")
    fat = [w for f in difat[:nfat] for w in words(sec(f))]

    def chain(start, table):
        while start < 0xFFFFFFFA:
            yield start
            start = table[start]

    read = lambda start: b"".join(sec(x) for x in chain(start, fat))
    dirs = read(dirstart)
    entries = []
    for k in range(0, len(dirs), 128):
        e = dirs[k:k + 128]
        nl = int.from_bytes(e[64:66], "little")
        entries.append((e[:max(nl - 2, 0)].decode("utf-16-le"), e[66],
                        int.from_bytes(e[116:120], "little"),
                        int.from_bytes(e[120:124], "little")))
    ministream = read(entries[0][2])
    minifat = [w for x in chain(minifat_start, fat) for w in words(sec(x))]
    streams = {}
    for name, typ, start, size in entries:
        if typ != 2:
            continue
        if size >= cutoff:
            streams[name] = read(start)[:size]
        else:
            streams[name] = b"".join(ministream[x * mss:(x + 1) * mss]
                                     for x in chain(start, minifat))[:size]
    return streams


def _multi_select_columns(workbook_path: Path, codename: str | None) -> set:
    """Column letters where the sheet's Worksheet_Change macro joins picks as
    "old, new". Read from the template's own VBA (module = the sheet's code
    name); commented-out lines do not count. Empty when there is no macro."""
    with zipfile.ZipFile(workbook_path) as zf:
        if "xl/vbaProject.bin" not in zf.namelist() or not codename:
            return set()
        vba = zf.read("xl/vbaProject.bin")
    module = _ole_streams(vba).get(codename, b"")
    at = module.find(b"\x00Attribut")
    if at < 3:
        return set()
    source = _ovba_decompress(module, at - 3).decode("latin-1")
    live = "\n".join(line for line in source.splitlines()
                     if not line.lstrip().startswith("'"))
    if 'Oldvalue & ", " & Newvalue' not in live:
        return set()
    cols = set()
    for cond in re.findall(r"If\s+(Target\.column\s*=\s*\d+(?:\s+Or\s+Target\.column\s*=\s*\d+)*)\s+Then",
                           live, re.I):
        cols |= {get_column_letter(int(n)) for n in re.findall(r"\d+", cond)}
    return cols


def _sheet_xml_text(workbook_path: Path, sheet_index: int) -> str:
    with zipfile.ZipFile(workbook_path) as zf:
        names = zf.namelist()
        preferred = f"xl/worksheets/sheet{sheet_index + 1}.xml"
        if preferred in names:
            text = zf.read(preferred).decode("utf-8", "ignore")
            if "dataValidation" in text:
                return text
        best, best_text, best_n = "", "", -1
        for n in names:
            if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n):
                text = zf.read(n).decode("utf-8", "ignore")
                n_rules = (text.count("<dataValidation ")
                           + text.count("<x14:dataValidation "))
                if n_rules > best_n:
                    best, best_text, best_n = n, text, n_rules
        return best_text


def _x14_rules(sheet_text: str) -> list[dict]:
    """Parse x14 (extension) data validations — the real data-area rules that
    openpyxl drops. Returns type/operator/formulas plus xm:sqref ranges."""
    out = []
    for m in re.finditer(r"<x14:dataValidation\b([^>]*)>(.*?)</x14:dataValidation>",
                         sheet_text, re.S):
        attrs, body = m.group(1), m.group(2)
        t = re.search(r'\btype="([^"]+)"', attrs)
        sq = re.search(r"<xm:sqref>([^<]+)</xm:sqref>", body)
        if not t or not sq:
            continue
        op = re.search(r'\boperator="([^"]+)"', attrs)
        f1 = re.search(r"<x14:formula1>(.*?)</x14:formula1>", body, re.S)
        f2 = re.search(r"<x14:formula2>(.*?)</x14:formula2>", body, re.S)
        strip_tags = lambda g: re.sub(r"<[^>]+>", "", g).strip() if g else None
        out.append({"type": t.group(1),
                    "operator": op.group(1) if op else None,
                    "formula1": strip_tags(f1.group(1)) if f1 else None,
                    "formula2": strip_tags(f2.group(1)) if f2 else None,
                    "sqref": sq.group(1).strip()})
    return out


_REF_RE = re.compile(
    r"(?:'([^']+)'|([A-Za-z_ ]+?))!\$([A-Z]+)\$(\d+)(?::\$([A-Z]+)\$(\d+))?")


def _resolve_ref(ref: str, wb_values) -> tuple[str | None, list]:
    """Resolve 'Sheet'!$C$2:$C$5 (or a single cell) to the referenced values.
    wb_values must be loaded with data_only=True so cached cell values, not
    formulas, are returned."""
    m = _REF_RE.fullmatch(ref.strip())
    if not m:
        return None, []
    sheet = (m.group(1) or m.group(2)).strip()
    col1 = column_index_from_string(m.group(3))
    row1 = int(m.group(4))
    col2 = column_index_from_string(m.group(5) or m.group(3))
    row2 = int(m.group(6) or m.group(4))
    try:
        ws = wb_values[sheet]
    except KeyError:
        return None, []
    values = []
    for col in range(min(col1, col2), max(col1, col2) + 1):
        for row in range(min(row1, row2), max(row1, row2) + 1):
            v = ws.cell(row=row, column=col).value
            if v not in (None, ""):
                values.append(str(v))
            if len(values) >= MAX_RESOLVED:
                break
    return sheet, values


def known_custom_rule(formula, headers, sqref_col):
    """Classify an extracted `custom` validation against the one known 2023+
    formula (whitespace-normalized comparison). Returns structured semantics —
    target column/header, numeric requirement, and the three reference
    column-letter pairs, all derived from the FORMULA's own cell addresses
    mapped through the header row — when it matches and its target column
    agrees with the sqref column. Returns None for any drift, which the
    caller must record as unenforced ("template formula changed")."""
    norm = re.sub(r"\s+", "", str(formula or "")).upper()
    # Drift gate: ONLY the exact known constant is enforced. The regex below
    # is deliberately looser (any column letters); it only extracts the
    # addresses once equality has already established the formula's identity,
    # so a look-alike formula (e.g. SUM(Z13:AB13)) can never slip through.
    if norm != KNOWN_XLOW_CUSTOM_FORMULA.upper():
        return None
    m = _KNOWN_CUSTOM_RE.match(norm)
    if not m:
        return None
    target_col, row_anchor = re.match(r"([A-Z]{1,3})(\d+)", m.group(1)).groups()
    if target_col != sqref_col:
        return None
    target_header = headers.get(target_col)
    if not target_header:
        return None
    pairs = []
    for hi, lo in re.findall(rf"SUM\(({_COL})\d+:({_COL})\d+\)", norm):
        h_hi, h_lo = headers.get(hi), headers.get(lo)
        if not h_hi or not h_lo:
            return None
        pairs.append([h_hi, h_lo])
    return {"target_column": target_col, "target_header": target_header,
            "numeric": True, "row_anchor": int(row_anchor),
            "reference_pairs": pairs}


def _reporting_year(wb, workbook_path: Path) -> int:
    """The form's reporting year: "Start Here" sheet, cell B5 (A5 reads
    "Reporting Calendar Year"). Not the filename."""
    if START_SHEET not in wb.sheetnames:
        sys.exit(f"{workbook_path}: no '{START_SHEET}' sheet to read the reporting year from")
    value = wb[START_SHEET]["B5"].value
    try:
        if isinstance(value, bool):
            raise ValueError
        year = int(value.strip()) if isinstance(value, str) else int(value)
        ok = 1990 <= year <= 2100 and (isinstance(value, str) or value == year)
    except (TypeError, ValueError):
        ok = False
    if not ok:
        sys.exit(f"{workbook_path}: '{START_SHEET}'!B5 is {value!r}, not a reporting year")
    return year


def extract_spec(workbook_path: Path) -> dict:
    """Read one workbook's Table A2 into a spec dict: enforced rules (main +
    x14, data-area only), unenforced rules with reasons, provenance."""
    workbook_path = Path(workbook_path)
    wb = openpyxl.load_workbook(workbook_path, data_only=False)
    ws = wb[SHEET]

    header_row, headers = None, {}
    for row in range(1, 81):
        values = {c: ws.cell(row=row, column=c).value for c in range(1, ws.max_column + 1)}
        named = {c: v for c, v in values.items() if v}
        if "A2_1_ID" in named.values() and "A2_18_Affordable" in named.values():
            header_row = row
            headers = {get_column_letter(c): v for c, v in named.items()}
            break
    if header_row is None:
        sys.exit(f"{workbook_path}: no header row with A2_1_ID and A2_18_Affordable in {SHEET}")

    data_start = _data_start(ws, header_row)
    data_end = _data_end(ws, data_start)
    rules, unenforced, unspecified = [], [], 0
    custom_seen = set()
    claimed = {}  # column -> [(min_row, max_row)] already governed, file order

    def classify(header, col, rtype, f1, f2, op, source, rows):
        if rtype is None:
            return
        # Two rules on the same cells: Excel applies the first one in file
        # order (verified 2026-11-17 by asking Excel for the active rule on
        # Campbell2024 AT13/AT500/AT1000, which carries 0..20 then 0..100).
        # The later rule is shadowed only when earlier rules cover ALL of its
        # data-area rows; a partial overlap keeps it (flagged), since it still
        # governs the rows the earlier rules do not reach.
        lo, hi = max(rows[0], data_start), min(rows[1], data_end)
        earlier = claimed.get(col, [])
        reach = lo  # first data row not yet covered by the earlier rules
        for a, b in sorted(earlier):
            if a <= reach:
                reach = max(reach, b + 1)
        partial = reach <= hi and any(a <= hi and lo <= b for a, b in earlier)
        if earlier and reach > hi:
            unenforced.append({"a2_header": header, "column": col, "type": rtype,
                               "formula1": f1, "formula2": f2, "source": source,
                               "reason": "shadowed by an earlier rule on the "
                                         "same cells (Excel applies the first)"})
            return
        claimed.setdefault(col, []).append((lo, hi))
        flag = {"partial_overlap": True} if partial else {}
        if rtype == "custom":
            known = known_custom_rule(f1, headers, col)
            if known:
                # Structured references travel with the recognized source rule.
                key = (known["target_header"], re.sub(r"\s+", "", str(f1)))
                if key not in custom_seen:
                    custom_seen.add(key)
                    rules.append({"a2_header": known["target_header"],
                                  "column": known["target_column"],
                                  "type": rtype, "formula1": f1,
                                  "formula2": None, "operator": None,
                                  "source": source, "custom": known, **flag})
                return
            # Drift gate: anything but the exact known formula stays unaudited.
            unenforced.append({"a2_header": header, "column": col, "type": rtype,
                               "formula1": f1, "source": source,
                               "reason": "template formula changed"})
            return
        rules.append({"a2_header": header, "column": col, "type": rtype,
                      "formula1": f1, "formula2": f2, "operator": op,
                      "source": source, **flag})

    for dv in ws.data_validations.dataValidation:
        for rng in dv.sqref.ranges:
            in_data = not (rng.max_row < data_start or rng.min_row > data_end)
            cols = [get_column_letter(c) for c in range(rng.min_col, rng.max_col + 1)]
            if dv.type is None:
                if in_data:
                    unspecified += len(cols)
                continue
            for col in cols:
                header = headers.get(col)
                if not header:
                    if in_data:
                        unenforced.append({
                            "a2_header": None, "column": col, "type": dv.type,
                            "formula1": None if dv.formula1 is None else str(dv.formula1),
                            "formula2": None if dv.formula2 is None else str(dv.formula2),
                            "source": "main", "reason": NO_HEADER_REASON})
                    continue
                if in_data:
                    classify(header, col, dv.type,
                             None if dv.formula1 is None else str(dv.formula1),
                             None if dv.formula2 is None else str(dv.formula2),
                             None if dv.operator is None else str(dv.operator),
                             "main", (rng.min_row, rng.max_row))
                else:
                    unenforced.append({
                        "a2_header": header, "column": col, "type": dv.type,
                        "formula1": None if dv.formula1 is None else str(dv.formula1),
                        "source": "main",
                        "reason": ("template strip (above data area)"
                                   if rng.max_row < data_start
                                   else "overflow rows (below data area)")})

    sheet_text = _sheet_xml_text(workbook_path, wb.sheetnames.index(SHEET))
    wb_values = openpyxl.load_workbook(workbook_path, data_only=True)
    for xr in _x14_rules(sheet_text):
        f1, resolved = xr["formula1"], None
        if xr["type"] == "list" and f1 and not f1.startswith('"'):
            if _REF_RE.fullmatch(f1.strip()):
                resolved = _resolve_ref(f1, wb_values)[1]
            if not resolved:
                unenforced.append({"type": "list", "formula1": f1,
                                   "source": "x14", "sqref": xr["sqref"],
                                   "reason": "list reference resolved to no values"})
                continue
        elif f1 and ("!" in f1 or f1.startswith("=")):
            unenforced.append({"type": xr["type"], "formula1": f1, "source": "x14",
                               "sqref": xr["sqref"],
                               "reason": "non-list reference rule not evaluated"})
            continue
        for rng in xr["sqref"].split():
            cells = re.findall(r"([A-Z]+)(\d+)", rng)
            rows = (int(cells[0][1]), int(cells[-1][1]))
            if rows[1] < data_start or rows[0] > data_end:
                unenforced.append({"type": xr["type"], "formula1": f1,
                                   "source": "x14", "sqref": rng,
                                   "reason": "outside the data area"})
                continue
            first, last = (column_index_from_string(c) for c in
                           (cells[0][0], cells[-1][0]))
            for col in (get_column_letter(i) for i in range(first, last + 1)):
                header = headers.get(col)
                if not header:
                    unenforced.append({"a2_header": None, "column": col,
                                       "type": xr["type"], "formula1": f1,
                                       "formula2": xr["formula2"], "source": "x14",
                                       "sqref": rng, "reason": NO_HEADER_REASON})
                    continue
                if xr["type"] == "list":
                    allowed = json.dumps(resolved) if resolved is not None else f1
                    classify(header, col, "list", allowed, None, None, "x14", rows)
                else:
                    classify(header, col, xr["type"], f1, xr["formula2"],
                             xr["operator"], "x14", rows)

    # Columns where the template's own macro appends each new pick as
    # "old, new" (HCD's multi-select). Their list rules check each item.
    multi = _multi_select_columns(workbook_path, ws.sheet_properties.codeName)
    for rule in rules:
        if rule["type"] == "list" and rule["column"] in multi:
            rule["multi_select"] = True

    seen, unique_unenforced = set(), []
    for u in unenforced:
        key = json.dumps(u, sort_keys=True)
        if key not in seen:
            seen.add(key)
            unique_unenforced.append(u)

    year = FORM_REPORTING_YEARS.get(workbook_path.name)
    if year is None:
        year = _reporting_year(wb, workbook_path)

    return {
        "workbook": workbook_path.name,
        "sha256": _sha256(workbook_path),
        "reporting_year": year,
        "extracted_at": datetime.now().isoformat(timespec="seconds"),
        "sheet": SHEET,
        "header_row": header_row,
        "data_start": data_start,
        "data_end": data_end,
        "headers": headers,
        "rules": rules,
        "unenforced": unique_unenforced,
        "unspecified_type_slots": unspecified,
    }


def a2_header_to_apr_columns(headers) -> dict:
    """A2 header name -> cleaned-CSV column name: the repair script's own
    mapping (imported, never re-declared) plus A2_DATE_TO_APR_COLUMNS, which
    this module carries for workbook extraction."""
    a2_row = {h: h for h in headers}
    mapped = _repair_module().map_a2_row_to_apr_record(a2_row, {})
    result = {header: col for col, header in mapped.items() if header in headers}
    result.update({h: c for h, c in A2_DATE_TO_APR_COLUMNS.items() if h in headers})
    return result


def _allowed_items(formula1) -> list:
    """The items of a list rule: a JSON array (x14 references resolved to
    values) or a quoted comma string (main validations)."""
    f1 = formula1 or ""
    if f1.startswith("["):
        items = [a.strip().strip('"') for a in json.loads(f1) if str(a).strip()]
    else:
        items = [a.strip() for a in f1.strip('"').split(",")]
    return [a for a in items if a]


def build_canonical(specs: list[dict]) -> dict:
    """Merge per-workbook specs into one canonical rule set.

    Rules are keyed by (APR column, type, formula1, formula2, operator); a list
    rule is keyed by its set of items instead of its spelling. Each carries its
    template provenance and `years`, the reporting years (Start Here!B5) of the
    forms that carry it (governing form, see module docstring). Workbook
    provenance and the named assumptions travel with it.
    """
    workbooks, merged, unmapped = [], {}, []
    for spec in sorted(specs, key=lambda s: s["workbook"]):
        name = spec["workbook"]
        year = spec["reporting_year"]
        workbooks.append({k: spec[k] for k in
                          ("workbook", "sha256", "extracted_at", "header_row",
                           "reporting_year", "unspecified_type_slots")})
        mapping = a2_header_to_apr_columns(set(spec["headers"].values()))
        for rule in spec["rules"]:
            col = mapping.get(rule["a2_header"])
            if col is None:
                unmapped.append({"a2_header": rule["a2_header"],
                                 "type": rule["type"],
                                 "formula1": rule["formula1"],
                                 "reason": "template column not in the APR CSV mapping",
                                 "template": name})
                continue
            multi = bool(rule.get("multi_select"))
            if rule["type"] == "list":
                key = (col, "list", frozenset(_allowed_items(rule["formula1"])), multi)
            else:
                key = (col, rule["type"], rule["formula1"], rule["formula2"],
                       rule["operator"], multi)
            entry = merged.setdefault(key, {
                "apr_column": col,
                "a2_headers": [],
                "type": rule["type"],
                "formula1": rule["formula1"],
                "formula2": rule["formula2"],
                "operator": rule["operator"],
                "interpreted_operator": ("in" if rule["type"] == "list" else
                                         "custom" if rule["type"] == "custom" else
                                         "between" if rule["operator"] is None
                                         and rule["formula2"] is not None else
                                         {"greaterThanOrEqual": ">=",
                                          "greaterThan": ">",
                                          "lessThanOrEqual": "<=",
                                          "lessThan": "<"}.get(
                                              rule["operator"],
                                              rule["operator"] or ">=")),
                "multi_select": multi,
                "sources": [],
                "templates": [],
                "years": [],
            })
            if rule["a2_header"] not in entry["a2_headers"]:
                entry["a2_headers"].append(rule["a2_header"])
            if rule["source"] not in entry["sources"]:
                entry["sources"].append(rule["source"])
            if name not in entry["templates"]:
                entry["templates"].append(name)
            if rule.get("partial_overlap"):
                entry["partial_overlap"] = True
            if year not in entry["years"]:
                entry["years"] = sorted(entry["years"] + [year])
            custom = rule.get("custom")
            if custom:
                refs = [[mapping.get(h) for h in pair]
                        for pair in custom.get("reference_pairs", [])]
                if all(c for pair in refs for c in pair):
                    entry["interpreted_operator"] = "custom"
                    entry["custom"] = {"numeric": True,
                                       "reference_apr_columns": refs}
    rules = sorted(merged.values(), key=lambda r: (r["apr_column"], r["type"] or ""))
    supported = {">=", ">", "<=", "<", "between", "notBetween", "equal",
                 "in", "custom"}
    enforced, unenforced = [], []
    for rule in rules:
        if rule["interpreted_operator"] in supported:
            enforced.append(rule)
        elif rule["type"] == "custom":
            unenforced.append({"apr_column": rule["apr_column"],
                               "type": rule["type"], "formula1": rule["formula1"],
                               "operator": rule["operator"], "templates": rule["templates"],
                               "reason": "custom rule references columns "
                                         "outside the APR mapping"})
        else:
            unenforced.append({"apr_column": rule["apr_column"],
                               "type": rule["type"], "formula1": rule["formula1"],
                               "operator": rule["operator"], "templates": rule["templates"],
                               "reason": f"operator {rule['operator']!r} not supported"})
    # Per-template unenforced entries (and unmapped rules) merge with the
    # canonical-level ones above; identical entries collapse into one carrying
    # every template it came from.
    seen_unenforced = {}
    per_template = [(spec["workbook"], u) for spec in
                    sorted(specs, key=lambda s: s["workbook"])
                    for u in spec.get("unenforced", [])]
    per_template += [(u["template"], u) for u in unmapped]
    for name, u in per_template:
        key = json.dumps({k: v for k, v in u.items() if k != "template"},
                         sort_keys=True)
        if key in seen_unenforced:
            if name not in seen_unenforced[key]["templates"]:
                seen_unenforced[key]["templates"].append(name)
        else:
            entry = {k: v for k, v in u.items() if k != "template"}
            entry["templates"] = [name]
            seen_unenforced[key] = entry
            unenforced.append(entry)
    return {
        "workbooks": workbooks,
        "rules": enforced,
        "unenforced": unenforced,
        "assumptions": ASSUMPTIONS,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
    }


def workbook_dataframe(workbook_path: Path, spec: dict) -> pd.DataFrame:
    """The template's own Table A2 data rows, as a DataFrame keyed by APR
    column names. Workbook datetimes are rendered in the CSV's date format."""
    wb = openpyxl.load_workbook(workbook_path, data_only=True)
    ws = wb[SHEET]
    header_row = spec["header_row"]
    headers = {c: ws.cell(row=header_row, column=c).value
               for c in range(1, ws.max_column + 1)}
    rows = []
    data_start = spec.get("data_start", spec["header_row"] + 1)
    for row in range(data_start, ws.max_row + 1):
        # Workbook dates render as the CSV's own YYYY-MM-DD text (measured exact).
        vals = {h: (v.strftime("%Y-%m-%d") if isinstance(v, date) else v)
                for h, v in ((h, ws.cell(row=row, column=c).value)
                             for c, h in headers.items() if h)}
        if any(v not in (None, "") for v in vals.values()):
            rows.append(vals)
    df = pd.DataFrame(rows)
    mapping = a2_header_to_apr_columns(set(spec["headers"].values()))
    return df.rename(columns=mapping)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workbook", action="append", required=True,
                        help="template .xlsm to extract (repeatable)")
    parser.add_argument("--spec-out", default=str(THIS_DIR / "template_spec.json"))
    parser.add_argument("--write-spec", action="store_true",
                        help="write the canonical extraction JSON")
    parser.add_argument("--check-spec", help="compare extraction with this JSON")
    args = parser.parse_args(argv)

    specs = [extract_spec(Path(path)) for path in args.workbook]
    canonical = build_canonical(specs)
    spec_text = json.dumps(canonical, indent=2) + "\n"
    if args.check_spec:
        current = json.loads(Path(args.check_spec).read_text())
        old_rules = {json.dumps(rule, sort_keys=True) for rule in current["rules"]}
        new_rules = {json.dumps(rule, sort_keys=True) for rule in canonical["rules"]}
        old_hashes = {workbook["workbook"]: workbook["sha256"]
                      for workbook in current["workbooks"]}
        new_hashes = {workbook["workbook"]: workbook["sha256"]
                      for workbook in canonical["workbooks"]}
        changed = old_rules != new_rules or old_hashes != new_hashes
        print("spec drift detected" if changed else "spec unchanged")
        return 2 if changed else 0
    if args.write_spec:
        Path(args.spec_out).write_text(spec_text)
        print(f"spec: {len(canonical['rules'])} rules from {len(specs)} template(s) -> {args.spec_out}")
    else:
        print(f"spec: {len(canonical['rules'])} rules from {len(specs)} template(s) (not written; pass --write-spec)")
    return 0


if __name__ == "__main__":
    sys.exit(main())


