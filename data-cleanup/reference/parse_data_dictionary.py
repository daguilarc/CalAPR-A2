#!/usr/bin/env python3
"""Render HCD's Table A2 data dictionary (the .docx beside this script) as tablea2_data_dictionary.json.

Reader: the dictionary check in `data-cleanup/tablea2_parsefilter_repair.py` (`check_dictionary`), which needs a versioned reference that does not depend on
~/Downloads or on pandoc at test time. Run once: python3 parse_data_dictionary.py (needs pandoc).
Output: {"source_sha256", "fields": [{name, label, type, definition, valid_values}]}; `valid_values` is the
cell's lines, blank lines dropped.
"""
import hashlib
import json
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
DOCX = HERE / "annualprogressreport_tablea2_datadictionary-2.docx"
OUT = HERE / "tablea2_data_dictionary.json"


def _text(node):
    """Plain text of a pandoc AST node; a line break or a block boundary is a newline."""
    if isinstance(node, list):
        return "".join(_text(n) for n in node)
    kind, content = node["t"], node.get("c")
    if kind == "Str":
        return content
    if kind == "Space":
        return " "
    if kind in ("SoftBreak", "LineBreak"):
        return "\n"
    if kind in ("Plain", "Para"):
        return _text(content) + "\n"
    if kind in ("Strong", "Emph", "Span", "Link", "Underline"):
        return _text(content[-2] if kind in ("Span", "Link") else content)
    return ""


def main():
    ast = json.loads(subprocess.run(["pandoc", "-t", "json", str(DOCX)], capture_output=True, text=True,
                                    check=True).stdout)
    (table,) = [b for b in ast["blocks"] if b["t"] == "Table"]
    fields = []
    for body in table["c"][4]:
        for row in body[3]:
            cells = [_text(cell[4]).replace("\n", " ").strip() if i < 3 else _text(cell[4])
                     for i, cell in enumerate(row[1])]
            name, label, kind, definition, values = (cells + [""] * 5)[:5]
            if name == "Field Name":  # the header row
                continue
            fields.append({"name": name, "label": label, "type": kind,
                           "definition": " ".join(definition.split()),
                           "valid_values": [v.strip() for v in values.split("\n") if v.strip()]})
    OUT.write_text(json.dumps({"source_sha256": hashlib.sha256(DOCX.read_bytes()).hexdigest(), "fields": fields},
                              indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{len(fields)} fields -> {OUT}")


if __name__ == "__main__":
    main()
