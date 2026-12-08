"""Build docs/cleaning.html: prose from body.md (pandoc), flowcharts, code excerpts and charts generated here.

Every figure is passed in from the full run's files, so none is typed by hand twice."""
import csv
import datetime
import html
import importlib.util
import json
import re
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

REPO = Path(sys.argv[1])
RUN = Path(sys.argv[2])  # a tools/run_g.sh run directory: verify_log.csv, and the outputs under out/
OUT = RUN / "out"
HERE = Path(__file__).resolve().parent
SCRIPT = REPO / "data-cleanup/tablea2_parsefilter_repair.py"
SRC = SCRIPT.read_text().split("\n")
EDGE = json.load(open(REPO / "data-cleanup/reference/edge_cases.json", encoding="utf-8"))["edge_cases"]
BLOB = "https://github.com/daguilarc/CalAPR-A2/blob/main/data-cleanup/tablea2_parsefilter_repair.py"


def n(x):
    return f"{x:,}"


def pct(a, b):
    return f"{100 * a / b:.4f}%"


# ---- figures from the run -------------------------------------------------------------------------------
_spec = importlib.util.spec_from_file_location("tablea2_parsefilter_repair", SCRIPT)
_script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_script)
_script_year = _script.extract_year_from_date
# The export's date, the script's `EXPORT_DATE`, only when tablea2.csv is that export (MX1).
_header = _script.record_header(REPO / "tablea2.csv")
assert _header.endswith(" Export)"), f"tablea2.csv is not the export the script names (EXPORT_SHA256): {_header}"
EXPORT_DATE = datetime.datetime.strptime(_script.EXPORT_DATE, "%Y-%m-%d")
verify = list(csv.DictReader(open(RUN / "verify_log.csv", newline="")))
removed = defaultdict(set)
for r in verify:
    if r["action"] in ("row_removed", "row_deduplicated"):
        removed[r["rule"]].add(r["src"])
cells = Counter((r["action"], r["rule"]) for r in verify if r["action"] in ("stage_blanked", "stage_relocated"))
units = Counter()
for r in verify:
    if r["action"] in ("stage_blanked", "stage_relocated") and (r["stage_count"] or "").lstrip("-").isdigit():
        units[r["action"]] += int(r["stage_count"])
flags = Counter(r["rule"] for r in verify if r["action"] == "record_flagged")
typo_rows = list(csv.DictReader(open(OUT / "possible_typos.csv", newline="")))
typos = len(typo_rows)
# The five far-future dates the page names, and the reading each is counted under.
FAR_FUTURE = {("entitlement", "2819-03-01", "2019-03-01"), ("permit", "2109-11-13", "2019-11-13"),
              ("permit", "2048-03-20", "2018-03-20"), ("entitlement", "2035-03-05", "2025-03-05"),
              ("completion", "2035-03-05", "2025-03-05")}
far = {(r["stage"], r["value_as_entered"], r["interpreted_value"]) for r in typo_rows
       if r["kind"] == "date_interpreted" and r["value_as_entered"][:4] > "2030"}
assert far == FAR_FUTURE, far
with open(OUT / "tablea2_cleaned_parsefilter_repair.csv", newline="", encoding="utf-8") as fh:
    written = sum(1 for _ in csv.reader(fh)) - 1
# The export's rows, and HCD's original date filter on it: a row passes when its first parseable date (permit, then
# entitlement, then completion) falls in its reporting year; a row with no parseable date is excluded.
ORIGINAL_PASS = ORIGINAL_OUT = 0
with open(REPO / "tablea2.csv", newline="", encoding="utf-8") as fh:
    for r in csv.DictReader(fh):
        first = next((y for y in (_script_year(r[c]) for c in ("BP_ISSUE_DT1", "ENT_APPROVE_DT1", "CO_ISSUE_DT1"))
                      if y is not None), None)
        if first is not None and str(first) == r["YEAR"]:
            ORIGINAL_PASS += 1
        else:
            ORIGINAL_OUT += 1
TOTAL = ORIGINAL_PASS + ORIGINAL_OUT
no_stage = len(removed["no_counted_stage"])
dups = len(set().union(*(v for k, v in removed.items() if k != "no_counted_stage")))
gone = no_stage + dups
relocated = sum(v for (a, _), v in cells.items() if a == "stage_relocated")
blanked = sum(v for (a, _), v in cells.items() if a == "stage_blanked")
assert written == TOTAL - gone + relocated, (written, TOTAL, gone, relocated)
DEDUP_RULES = ("identical_row", "blank_field_copy", "blank_id_copy", "same_filing_one_date", "d1t", "malformed_apn_copy")
assert set(removed) - {"no_counted_stage"} == set(DEDUP_RULES), set(removed)
assert sum(len(removed[k]) for k in DEDUP_RULES) == dups, "a removed row has two rules"
NAMED_BLANKS = ("owned_elsewhere", "out_of_window", "s2_1_once")
# The export's values that conflict with HCD's data dictionary, from the script's own check run on tablea2.csv (DC1, DC3).
DICT_STATED = 0  # body.md section 5 says no value conflicts; the build stops if the check finds one
dictionary = Counter()
for r in _script.check_dictionary(_script.load_records(REPO / "tablea2.csv"), "input"):
    dictionary[r["rule"]] += int(r["cells"])
assert sum(dictionary.values()) == DICT_STATED, (sum(dictionary.values()), dict(dictionary))
sci = [r for r in typo_rows if r["kind"] == "apn_exponent_format"]  # parcel numbers in scientific notation
sci_by = Counter(r["JURIS_NAME"] for r in sci)
assert [j for j, _ in sci_by.most_common(2)] == ["CHINO", "SAN BERNARDINO COUNTY"], sci_by.most_common(2)
sci_years = sorted({r["YEAR"] for r in sci})
F = dict(
    total=n(TOTAL), written=n(written), gone=n(gone), gone_pct=pct(gone, TOTAL), no_stage=n(no_stage), dups=n(dups),
    identical=n(len(removed["identical_row"])), blank_field=n(len(removed["blank_field_copy"])),
    blank_id=n(len(removed["blank_id_copy"])), blank_copies=n(len(removed["blank_field_copy"]) + len(removed["blank_id_copy"])),
    one_date=n(len(removed["same_filing_one_date"])), d1t=n(len(removed["d1t"])),
    unlabeled=n(flags["unlabeled_identical_row"]), relocated=n(relocated), relocated_units=n(units["stage_relocated"]),
    blanked=n(blanked), blanked_units=n(units["stage_blanked"]),
    owned=n(cells[("stage_blanked", "owned_elsewhere")]), out_window=n(cells[("stage_blanked", "out_of_window")]),
    once=n(cells[("stage_blanked", "s2_1_once")]),
    blanked_other=n(blanked - sum(cells[("stage_blanked", rule)] for rule in NAMED_BLANKS)),
    malformed_apn=n(len(removed["malformed_apn_copy"])), typos=n(typos), interpreted=n(flags["date_interpreted"]),
    orig_out=n(ORIGINAL_OUT), orig_out_pct=pct(ORIGINAL_OUT, TOTAL), orig_pass=n(ORIGINAL_PASS),
    dict_in=n(sum(dictionary.values())),
    edge_cases=n(sum(1 for c in EDGE if c['category'] not in (_script.DATE_READING, _script.PREFIX))),
    edge_records=n(sum(len(c['records']) for c in EDGE if c['category'] != _script.DATE_READING)),
    once_kept=n(flags["s2_1_high_likelihood"]),
    once_kept_units=n(sum(int(r["stage_count"]) for r in verify if r["action"] == "record_flagged"
                          and r["rule"] == "s2_1_high_likelihood" and (r["stage_count"] or "").isdigit())),
    copies_all=n(len(removed["blank_field_copy"]) + len(removed["blank_id_copy"]) + len(removed["malformed_apn_copy"])),
    one_date_all=n(len(removed["same_filing_one_date"]) + len(removed["d1t"])),
    granularity=n(cells[("stage_blanked", "granularity_subset")]),
    published=n(sum(1 for r in verify if r["action"] == "stage_count_published")),
    apn_sci=n(len(sci)), apn_chino=n(sci_by["CHINO"]), apn_sbc=n(sci_by["SAN BERNARDINO COUNTY"]),
    apn_first=sci_years[0], apn_last=sci_years[-1],
    export_date=f"{EXPORT_DATE:%B} {EXPORT_DATE.day}, {EXPORT_DATE.year}",
    run_date=datetime.date.fromtimestamp((RUN / "verify_log.csv").stat().st_mtime).strftime("%B %-d, %Y"),
)


# ---- code excerpts --------------------------------------------------------------------------------------
def lines_of(first_line_text, last_line_text, start_at=1):
    a = next(i for i in range(start_at - 1, len(SRC)) if first_line_text in SRC[i])
    b = next(i for i in range(a, len(SRC)) if last_line_text in SRC[i])
    return a + 1, b + 1


def excerpt(caption, first, last):
    a, b = lines_of(first, last)
    body = "\n".join(SRC[a - 1:b])
    return (f'<figure class="code"><figcaption>{caption} <a href="{BLOB}#L{a}-L{b}">Source L{a}–{b} ↗</a></figcaption>'
            f'<pre><code data-source-start="{a}" data-source-end="{b}">{html.escape(body)}</code></pre></figure>')


def link(label, first, last):
    a, b = lines_of(first, last)
    return f'<p class="source"><a href="{BLOB}#L{a}-L{b}">{label} ↗</a></p>'


X = dict(
    main=link("Pipeline steps in main()", "def main(*, verify_log=None", '    print(f"Output cleaned data:'),
    ignored=excerpt("Columns ignored in whole-row comparison", "IDENTITY_IGNORED_COLUMNS = frozenset", "IDENTITY_IGNORED_COLUMNS = frozenset"),
    dedup=excerpt("Duplicate removal", "    for group in _exact_groups(frame, core_columns):", 'removed[src] = RowDisposition("row_deduplicated", "identical_row", survivor)'),
    dictlink=link("Dictionary check", "def check_dictionary(frame, which, dictionary_path=DICTIONARY_PATH):", "    return rows"),
)


# ---- diagrams -------------------------------------------------------------------------------------------
def node(text, small="", kind=""):
    return f'<div class="flow-node {kind}">{text}{f"<small>{small}</small>" if small else ""}</div>'


def row(main, side=None, arrow="→"):
    if side is None:
        return f'<div class="flow-row">{main}<div></div><div></div></div>'
    return f'<div class="flow-row">{main}<div class="flow-arrow">{arrow}</div>{side}</div>'


def down(label=""):
    return f'<div class="flow-down" aria-hidden="true"><span>{label}</span></div>'


def yes_arrow():
    return '<span style="display:block;font-size:13px">Yes</span><span aria-hidden="true">→</span>'


FLOW_MAIN = ('<div class="diagram" role="group" aria-label="Main cleaning pipeline"><p class="flow-title"><strong>Figure 1. Main cleaning pipeline</strong></p><div class="flow">'
    + row(node("Load the export and check its structure",
               f"{F['total']} records, every one 69 fields; a malformed record stops the script, naming its line."))
    + down()
    + row(node("Check the export against HCD’s data dictionary",
               f"{F['dict_in']} values conflict with it; every value is left as entered."))
    + down()
    + row(node("Reporting year outside 2018–2025 or invalid? (Rule 1)", kind="decision"), node("0 rows dropped", kind="flow-side"))
    + down("Otherwise")
    + row(node("Read impossible stage dates as the edge cases give them (Rule 2)",
               f"{F['interpreted']} dates later than the export; each cell keeps its date as entered."))
    + down()
    + row(node("Decide which records are the same home (Rule 3)",
               "Records of one jurisdiction and county, compared by address, parcel number and permit number."))
    + down()
    + row(node("Read the edge cases (Rule 4)", f"{F['edge_cases']} cases settled by hand; a record they count is kept out of duplicate removal."))
    + down()
    + row(node("A repeat of another row? (Rules 5 to 7)", kind="decision"),
          node(f"{F['dups']} rows removed: identical (Rule 5), a copy with one value missing (Rule 6), or one stage date apart in one filing (Rule 7)", kind="flow-side"))
    + down("Otherwise")
    + row(node("Which year does each stage count in? (Rules 8 and 9)", kind="decision"),
          node(f"Counted in the year of its date ({F['relocated']} stages moved), once per home, or not at all", kind="flow-side"))
    + down()
    + row(node("Apply the edge cases’ counts (Rule 4)", f"{F['edge_records']} records’ stages, after Rule 9 and again after Rule 10."))
    + down()
    + row(node("A project row and its unit rows? (Rule 10)", kind="decision"),
          node(f"The filing with the largest total counts; {F['granularity']} cells of the others are not counted", kind="flow-side"))
    + down()
    + row(node("Remove rows with no counted stage (Rule 11)", f"{F['no_stage']} rows"))
    + down()
    + row(node("Publish running totals (Rule 12)", f"{F['published']} stages publish their difference; the decision matrix keeps the count as filed."))
    + down()
    + row(node("Write the cleaned CSV, possible typos and edge decision matrix (Rule 13)", f"{F['written']} rows in the cleaned CSV."))
    + '</div></div><div class="legend"><span>Step</span><span>Decision</span><span>Outcome</span></div>')

FLOW_DATE = ('<div class="diagram" role="group" aria-label="Date and reporting-year checks"><p class="flow-title"><strong>Figure 2. Date and reporting-year checks</strong></p><div class="flow">'
    + row(node("Rows after duplicate removal")) + down()
    + row(node("Check the date of each stage reporting homes")) + down()
    + f'<div class="flow-row">{node("Dated in the report year,<br>or undated?", kind="decision")}<div class="flow-arrow">{yes_arrow()}</div>'
      f'{node("Count in the report year, once per home; an undated stage with a dated same-count copy is not counted (see Rule 8 below)", kind="flow-side good")}</div>'
    + down("No")
    + f'<div class="flow-row">{node("Same home’s stage counted<br>from another row?", kind="decision")}<div class="flow-arrow">{yes_arrow()}</div>'
      f'{node("Not counted on this row", kind="flow-side")}</div>'
    + down("No")
    + row(node("Count in the year of its date if 2018–2025;<br>otherwise do not count")) + down()
    + '<div class="flow-node flow-full">Remove rows with no counted stage<small>With <code>--verify-log</code>, each change is listed in the verification log.</small></div>'
    + '</div></div>')

TRUTH = ('<div class="table-scroll"><table><caption style="text-align:left;color:#adb8b0;margin-bottom:12px">Stage date table, simplified (see Rule 9 below)</caption>'
         '<thead><tr><th>Dated in the reporting year?</th><th>Same home’s stage on another row?</th><th>Result</th></tr></thead><tbody>'
         '<tr><td>Yes</td><td>No, or only off-year copies</td><td>Count in the reporting year (off-year copies are not counted)</td></tr>'
         '<tr><td>Yes</td><td>Yes, in its own year, same count, date in another year</td><td>Counted once: permit and entitlement in the earlier year, completion in the later</td></tr>'
         '<tr><td>Yes</td><td>Yes, in its own year, different count</td><td>Both count, flagged</td></tr>'
         '<tr><td>No</td><td>Yes, counted there</td><td>Not counted on this row</td></tr>'
         '<tr><td>No</td><td>No</td><td>Count in the date’s year if 2018–2025; otherwise not counted</td></tr>'
         '<tr><td>No date</td><td>A dated copy with the same count</td><td>Not counted (see Rule 8 below); otherwise counted in the reporting year</td></tr></tbody></table></div>')


def bar(label, total_label, keep, drop, keep_label, drop_label):
    whole = keep + drop
    return (f'<div class="date-filter-row"><div class="date-filter-label"><strong>{label}</strong><span>{total_label}</span></div>'
            f'<div class="date-filter-track" role="img" aria-label="{label}: {n(keep)} {keep_label} ({pct(keep, whole)}); {n(drop)} {drop_label} ({pct(drop, whole)})">'
            f'<span class="date-filter-segment date-filter-mint" style="width:{100 * keep / whole}%"></span>'
            f'<span class="date-filter-segment date-filter-orange" style="width:{100 * drop / whole}%"></span></div>'
            '<div class="date-filter-axis" aria-hidden="true"><span>0%</span><span>25%</span><span>50%</span><span>75%</span><span>100%</span></div>'
            f'<p class="date-filter-summary"><span class="mint-count">{n(keep)} {keep_label} ({pct(keep, whole)})</span> · '
            f'<span class="orange-count">{n(drop)} {drop_label} ({pct(drop, whole)})</span></p></div>')


CHART = ('<figure class="date-filter-chart" aria-label="Rows kept and excluded, original method and this script">'
         + bar("HCD’s original date filter method", f"{F['total']} rows", ORIGINAL_PASS, ORIGINAL_OUT, "rows kept", "rows excluded")
         + bar("This script", f"{F['total']} rows", TOTAL - gone, gone, "rows kept", "rows excluded")
         + '<div class="date-filter-key"><span style="--swatch:var(--mint)">Rows kept</span><span style="--swatch:#d39152">Rows excluded</span></div></figure>')

# ---- assemble -------------------------------------------------------------------------------------------
md = (HERE / "body.md").read_text()
for key, value in {**F, **{f"X_{k}": v for k, v in X.items()}, "FLOW_MAIN": FLOW_MAIN, "FLOW_DATE": FLOW_DATE,
                   "TRUTH": TRUTH, "CHART": CHART}.items():
    md = md.replace("{{" + key + "}}", value)
left = re.findall(r"\{\{\w+\}\}", md)
assert not left, left
body = subprocess.run(["pandoc", "-f", "markdown-auto_identifiers+raw_html", "-t", "html", "--section-divs", "--wrap=none"],
                      input=md, capture_output=True, text=True, check=True).stdout
page = (REPO / "docs/cleaning.html").read_text()
head = page[:page.index('<nav aria-label="On this page"')]
head = re.sub(r"<title>.*?</title>", "<title>How to (mostly) clean California's housing data</title>", head)
nav = ('<nav aria-label="On this page" style="padding-top:24px"><a href="#pipeline">Pipeline</a><a href="#dates">Date checks</a>'
       '<a href="#deduplication">Duplicate removal</a><a href="#outputs">Output files</a><a href="#diagnostics">Diagnostics</a>'
       '<a href="#history">Why CSVs break</a><a href="#recommendations">Recommendations</a><a href="#thanks">Acknowledgements</a></nav>')
tail = page[page.index("</main>"):]
(REPO / "docs/cleaning.html").write_text(head + nav + "<main>" + body + tail)
print("written; figures:", json.dumps(F))
