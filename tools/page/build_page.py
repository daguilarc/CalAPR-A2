"""Build docs/cleaning.html: prose from body.md (pandoc), flowcharts, code excerpts and charts generated here.

Every figure is passed in from the full run's files, so none is typed by hand twice."""
import csv
import datetime
import html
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
verify = list(csv.DictReader(open(RUN / "verify_log.csv", newline="")))
summary = list(csv.DictReader(open(OUT / "cleaning_summary.csv", newline="")))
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
TOTAL = 927_020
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
dictionary = defaultdict(Counter)
for r in summary:
    if r["action"].startswith("dictionary_violation_"):
        dictionary[r["action"].rsplit("_", 1)[1]][r["rule"]] += int(r["cells"])
ORIGINAL_PASS, ORIGINAL_OUT = 827_622, 99_398  # HCD's method on tablea2.csv (scratchpad run, 2026-12-05)
assert ORIGINAL_PASS + ORIGINAL_OUT == TOTAL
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
    dict_in=n(sum(dictionary["input"].values())), dict_out=n(sum(dictionary["output"].values())),
    hist_2025=n(dictionary["output"]["HISTORIC_SITES: dictionary category"]),
    edge_cases=n(len(EDGE)), edge_records=n(sum(len(c['records']) for c in EDGE)),
    once_kept=n(flags["s2_1_high_likelihood"]),
    once_kept_units=n(sum(int(r["stage_count"]) for r in verify if r["action"] == "record_flagged"
                          and r["rule"] == "s2_1_high_likelihood" and (r["stage_count"] or "").isdigit())),
    copies_all=n(len(removed["blank_field_copy"]) + len(removed["blank_id_copy"]) + len(removed["malformed_apn_copy"])),
    one_date_all=n(len(removed["same_filing_one_date"]) + len(removed["d1t"])),
    granularity=n(cells[("stage_blanked", "granularity_subset")]),
    published=n(sum(1 for r in verify if r["action"] == "stage_count_published")),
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
    load=excerpt("Loading the export", "def load_records(path):", "    return df"),
    main=link("Pipeline steps in main()", "def main(*, verify_log=None", '    print(f"Output cleaned data:'),
    cells=excerpt("Stage date checks", "        parts.append(pd.DataFrame({", '"undated": undated[keep], "tiers": tier_values}))'),
    offyear=excerpt("Off-year stage rule", "            same_owners = [o for o in x.owners", '            return CellDisposition("relocate", "only_record"'),
    ignored=excerpt("Columns ignored in whole-row comparison", "IDENTITY_IGNORED_COLUMNS = frozenset", "IDENTITY_IGNORED_COLUMNS = frozenset"),
    tokens=excerpt("Missing-ID tokens", "_MISSING_ID_TOKENS = frozenset", '    return "" if _is_missing_token(text) else text'),
    dedup=excerpt("Duplicate removal", "    for group in _exact_groups(frame, core_columns):", 'removed[src] = RowDisposition("row_deduplicated", "identical_row", survivor)'),
    dictlink=link("Dictionary check", "def dictionary_schema(dictionary, header, year):", "    return rows"),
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


FLOW_MAIN = ('<div class="diagram" role="group" aria-label="Main cleaning pipeline"><div class="flow">'
    + row(node("Load the export and check its structure",
               f"{F['total']} records, every one 69 fields; a malformed record stops the script, naming its line."))
    + down()
    + row(node("Check the export against HCD’s data dictionary",
               f"{F['dict_in']} cells break it; listed in the cleaning summary and left as entered."))
    + down()
    + row(node("Reporting year outside 2018–2025 or invalid? (Rule 1)", kind="decision"), node("0 rows dropped", kind="flow-side"))
    + down("Otherwise")
    + row(node("Read the edge cases (Rule 4)", f"{F['edge_cases']} cases settled by hand; a record they count is kept out of duplicate removal."))
    + down()
    + row(node("A repeat of another row? (Rules 5 to 7)", kind="decision"),
          node(f"Identical apart from the geocoder columns, a copy with one value missing, or one stage date apart in one filing: {F['dups']} rows removed ({F['identical']} identical, {F['copies_all']} copies, {F['one_date_all']} one date apart); {F['unlabeled']} identical rows with no permit and no house number are kept and flagged", kind="flow-side"))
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
    + row(node("Publish running totals (Rule 12)", f"{F['published']} stages publish their difference; the filed count is kept in its own column."))
    + down()
    + row(node("Check the cleaned rows against the dictionary", f"{F['dict_out']} cells; see section 6."))
    + down()
    + row(node("Write the cleaned CSV, possible typos, cleaning summary and edge decision matrix (Rule 13)", f"{F['written']} rows in the cleaned CSV."))
    + '</div></div><div class="legend"><span>Step</span><span>Decision</span><span>Outcome</span></div>')

FLOW_DATE = ('<div class="diagram" role="group" aria-label="Date and reporting-year checks"><div class="flow">'
    + row(node("Rows after duplicate removal")) + down()
    + row(node("Check the date of each stage reporting homes")) + down()
    + f'<div class="flow-row">{node("Dated in the report year,<br>or undated?", kind="decision")}<div class="flow-arrow">{yes_arrow()}</div>'
      f'{node("Count in the report year. If another report holds the same home’s stage in its own year with the same count and a date in another year, the home counts once (permit and entitlement in the earlier year, completion in the later); with different counts, both count. An undated stage with a dated copy of the same count is not counted (Rule 8).", kind="flow-side good")}</div>'
    + down("No")
    + f'<div class="flow-row">{node("Same home’s stage counted<br>from another row?", kind="decision")}<div class="flow-arrow">{yes_arrow()}</div>'
      f'{node("Not counted on this row", kind="flow-side")}</div>'
    + down("No")
    + row(node("Count in the year of its date if 2018–2025;<br>otherwise do not count")) + down()
    + '<div class="flow-node flow-full">Remove rows with no counted stage<small>With <code>--verify-log</code>, each change is listed in the verification log.</small></div>'
    + '</div></div><p class="flow-caption">Rows also face a separate 2018–2025 reporting-year check; every row of this export passes it.</p>')

TRUTH = ('<div class="table-scroll"><table><caption style="text-align:left;color:#adb8b0;margin-bottom:12px">Stage date table, simplified · Rule 9 in section 4 states every case; a separate valid-YEAR check applies</caption>'
         '<thead><tr><th>Dated in the reporting year?</th><th>Same home’s stage on another row?</th><th>Result</th></tr></thead><tbody>'
         '<tr><td>Yes</td><td>No, or only off-year copies</td><td>Count in the reporting year (off-year copies are not counted)</td></tr>'
         '<tr><td>Yes</td><td>Yes, in its own year, same count, date in another year</td><td>Counted once: permit and entitlement in the earlier year, completion in the later</td></tr>'
         '<tr><td>Yes</td><td>Yes, in its own year, different count</td><td>Both count, flagged</td></tr>'
         '<tr><td>No</td><td>Yes, counted there</td><td>Not counted on this row</td></tr>'
         '<tr><td>No</td><td>No</td><td>Count in the date’s year if 2018–2025; otherwise not counted</td></tr>'
         '<tr><td>No date</td><td>A dated copy with the same count</td><td>Not counted (Rule 8); otherwise counted in the reporting year</td></tr></tbody></table></div>')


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
         + bar("This script", f"{F['total']} rows", TOTAL - gone, gone, "rows kept", "rows removed")
         + '<div class="date-filter-key"><span style="--swatch:var(--mint)">Rows kept</span><span style="--swatch:#d39152">Rows excluded or removed</span></div></figure>')

rules = sorted(set(dictionary["input"]) | set(dictionary["output"]), key=lambda k: -dictionary["output"][k])
DICT_TABLE = ('<div class="table-scroll"><table><thead><tr><th>Column: check</th><th>Export</th><th>Cleaned file</th></tr></thead><tbody>'
              + "".join(f'<tr><td><code>{html.escape(k)}</code></td><td>{n(dictionary["input"][k])}</td><td>{n(dictionary["output"][k])}</td></tr>' for k in rules)
              + f'<tr><td><strong>Total</strong></td><td><strong>{F["dict_in"]}</strong></td><td><strong>{F["dict_out"]}</strong></td></tr></tbody></table></div>')

# ---- assemble -------------------------------------------------------------------------------------------
md = (HERE / "body.md").read_text()
for key, value in {**F, **{f"X_{k}": v for k, v in X.items()}, "FLOW_MAIN": FLOW_MAIN, "FLOW_DATE": FLOW_DATE,
                   "TRUTH": TRUTH, "CHART": CHART, "DICT_TABLE": DICT_TABLE}.items():
    md = md.replace("{{" + key + "}}", value)
left = re.findall(r"\{\{\w+\}\}", md)
assert not left, left
body = subprocess.run(["pandoc", "-f", "markdown-auto_identifiers+raw_html", "-t", "html", "--section-divs", "--wrap=none"],
                      input=md, capture_output=True, text=True, check=True).stdout
page = (REPO / "docs/cleaning.html").read_text()
head = page[:page.index('<nav aria-label="On this page"')]
head = re.sub(r"<title>.*?</title>", "<title>How to (mostly) clean California's housing data</title>", head)
nav = ('<nav aria-label="On this page" style="padding-top:24px"><a href="#pipeline">Pipeline</a><a href="#dates">Date checks</a>'
       '<a href="#deduplication">Duplicate removal</a><a href="#rules">Rules</a><a href="#outputs">Output files</a><a href="#diagnostics">Diagnostics</a>'
       '<a href="#history">Where the errors came from</a><a href="#recommendations">Recommendations</a></nav>')
tail = page[page.index("</main>"):]
(REPO / "docs/cleaning.html").write_text(head + nav + "<main>" + body + tail)
print("written; figures:", json.dumps(F))
