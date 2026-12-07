# CalAPR-A2

California HCD [Annual Progress Report (APR)](https://data.ca.gov/dataset/housing-element-annual-progress-report-apr-data-by-jurisdiction-and-year) Table A2 cleaning, maps and charts.

Project pages: [Housing map](https://daguilarc.github.io/CalAPR-A2/) · [Data-cleaning methods](https://daguilarc.github.io/CalAPR-A2/cleaning.html).

The data-cleaning guide walks through the Python script with flowcharts: how it counts each stage in the year its date falls in, how it removes duplicate rows, and how the export compares with HCD's data dictionary. It ends with recommendations for improving APR data quality.

## Housing maps

The static GitHub Pages site in `docs/` provides independent Geography,
Housing type, Development stage, Tenure, Inclusionary Program, Income Restrictions, and Year selectors.
It reads committed geometry, a compact sparse numerator cube, and generated
selector metadata. The browser combines unit counts and divides by the fixed
population to show units per 1,000 residents, with units/population in hover.
Cities use blue, whole counties orange, and cities plus unincorporated areas purple.
County outlines, including the state perimeter, stay visible in all views.

Rebuild from an existing local **cleaned Table A2 CSV**, from the repository root:

```bash
python3 -m maps.build_maps --input /path/to/tablea2_cleaned_parsefilter_repair.csv
```

The explicit CSV is the authority for housing counts; the map builder imports
`data-cleanup/apr_data.py` for shared APR loading, tenure/program flags, income
column names, and labels. It never runs the cleaning itself: if the cleaned CSV is
missing it stops and says to run the cleaning script first. The source CSV is not committed or fetched by the page. The builder
writes `docs/data/releases/2018-2025/` for `maps.geojson`, `map_data.json`, and
`provenance.json`. The checked-in page uses the 2018–2025 release in that
directory, built from the current cleaned file (921,798 rows); `provenance.json` records the input's SHA-256
and the figures of the page's ALI note, which a test checks against `docs/index.html`.

Geometry, feature IDs, and population remain the historical reference in
`maps/reference/jurisdictions.geojson` (source revision `62fea25`, population:
2020–2024 ACS 5-Year Estimates). Rebuilding counts does not refresh those
boundaries or denominators. Provenance separates the input basename, SHA-256,
actual build timestamp, row/year coverage, and policies from reference provenance.

Selection definitions:

- Housing types use the chart dictionary: Single Family Detached, Single Family
  Attached, Mobile Home, Accessory dwelling units, Two to four units, and Five or
  more units. All housing also includes unknown/malformed source types.
- All-unit Entitlements, Building permits, and Certificates of occupancy are
  **net of demolitions**, using the chart's existing stage assignment and signed
  `ent_net`, `bp_net`, `co_net` values. Negative corrections are retained. Stage
  choices/title use Entitlements, Building Permits, and Certificates of Occupancy,
  appending exactly “, Net of Demolitions” only for All Income + No Deed Restriction. Selecting a
  reported income category uses the base stage names with nothing appended. Stage and
  tenure selections are preserved. Tenure/program/geography changes do not
  control the suffix.
- Owner (for sale) and Renter use the chart flags; Both is their union, excluding
  unclassified tenure. Provenance reports the excluded rows and units.
- All projects includes ordinary/missing program values. Density bonus includes
  rows reporting DB; Non-bonus inclusionary includes INC without DB.
- Income Restrictions choices include separate Low and VLI+ selections and the
  combined **Low + VLI+** option. VLI+ folds reported VLOW, EXTREMELY_LOW, and
  ACUTELY_LOW columns; the map build stops if the cleaned CSV lacks any of them.
  The Low, VLI+, and Moderate deed-restricted selections use reported deed-
  restricted columns; they exclude non-deed-restricted units and the earlier
  undifferentiated ELI field. Deed-restricted units sum Low, VLI+ and Moderate.
  Demolition allocation is unavailable for
  income tiers. Housing defaults to Five or more units. All choices apply
  independently of housing type/program. The default is **All Income + No Deed Restriction**.
  **Extremely low (Deed-restricted)** separately sums reported EXTREMELY_LOW
  deed-restricted columns for the selected stage; it excludes non-deed-restricted
  units, ACUTELY_LOW, and stage-less ELI. **Acutely low (Deed-restricted)** does the same
  for the ACUTELY_LOW deed-restricted columns, excluding EXTREMELY_LOW. **All Income + No Deed Restriction**
  retains the existing net-of-demolitions measure. **None (No Deed Restrictions)**
  sums reported VLI+, Low and Moderate non-deed-restricted columns plus above-moderate
  units separately for each stage. It excludes stage-less ELI and uses reported counts
  without demolition allocation.

- Year defaults to **All Years**, with separate 2018–2025 choices. This is the
  year of the stage date: each stage counts in the year it happened, not the filing year.
- Whole county includes all reporting jurisdictions in that county. Each
  unincorporated residual is whole county minus mapped cities for every atomic
  count. Rates with absent/nonpositive population are null.

The exporter uses the existing Python dependencies.

To preview locally, run `python3 -m http.server 8765 --directory docs` and open
`http://localhost:8765/`. The existing `.github/workflows/maps-pages.yml` deploys
static `docs/` on qualifying pushes to `main` after GitHub Pages is configured
with **GitHub Actions** as its source. A local rebuild does not publish the site.

## Pipeline

Clean the raw HCD export, then build the housing map from the cleaned data.
Archived charts are optional and local-only.

| Step | Command |
|------|---------|
| **Data cleaning** | `python3 data-cleanup/tablea2_parsefilter_repair.py` |
| **Housing map release** | `python3 -m maps.build_maps --input tablea2_cleaned_parsefilter_repair.csv` |
| **Optional archived charts** | `cd archive/charts && python3 basic_apr_charts.py` |

Place the raw HCD export, `tablea2.csv`, at the repository root before running the cleaning pipeline; a fresh checkout does not include this input. The chart script runs cleaning automatically when its default cleaned CSV is missing. An explicit existing cleaned CSV input is read without another cleaning pass.

## Data cleaning

`data-cleanup/tablea2_parsefilter_repair.py` is the one cleaning script. Its input is the raw export, `tablea2.csv`
at the repository root (HCD's 69-column export, 2018–2025), and the reviewed decisions in `data-cleanup/reference/`:
`edge_cases.json` (the edge cases, each with its counted records), `date_corrections.json`, `planning_prefixes.json` and
`tablea2_data_dictionary.json`. It:

1. checks the file's structure and stops with the line number if any record has the wrong number of fields, a NUL
   byte, a carriage return inside a field, or text that is not UTF-8, or if a header name is blank, repeated,
   space-padded or split across lines (the current export has none of these); it also stops unless the header is the
   69-column export the rules were written for, in its order, naming the missing, extra or misplaced columns;
2. checks the export against HCD's Table A2 data dictionary: whole numbers, decimals and dates where the dictionary declares
   them, the score's range and eight categories' allowed values, by reporting year;
3. counts each stage (entitlement, building permit, completion) in the year of its date, removes duplicate rows and
   rows with no counted stage, and applies the reviewed decisions;
4. checks the cleaned rows against the data dictionary again;
5. writes its outputs to the repository root (or `--output DIR`).

```bash
python3 data-cleanup/tablea2_parsefilter_repair.py
```

Outputs:

- `tablea2_cleaned_parsefilter_repair.csv` — the cleaned data the maps and charts read. Its columns are the export's,
  in the export's order, plus `NO_ENTITLEMENTS_FILED`, `NO_BUILDING_PERMITS_FILED`, `NO_OTHER_FORMS_OF_READINESS_FILED`
  and `CASE_ID` for counts a reviewed decision replaced.
- `possible_typos.csv` — entered values the script flags as possible entry errors, including conflicts between copies of a
  row, each logged as entered.
- `cleaning_summary.csv` — counts of every change by action, rule, year and stage, and the data-dictionary violations
  of the export (`dictionary_violation_input`) and of the cleaned file (`dictionary_violation_output`).
- `edge_decision_matrix.csv` — the edge cases (the cases settled by hand), one row per record, written from
  `data-cleanup/reference/edge_cases.json`; the published copy is `docs/data/edge_decision_matrix.csv`.

`--verify-log PATH` also writes one record per change, with the row's position in the export.

On the current export (927,020 rows) the script removes 41,613 rows (38,141 with no counted stage after the date
rules and edge cases, and 3,472 duplicates), moves 36,391 stages into rows of their own year, and writes 921,798 rows.
The export has 3,184 data-dictionary violations; the cleaned file has 3,543.

## Tests

From the repository root:

```bash
python3 -m unittest discover -s tests
```

`tools/run_t.sh RUN_DIR` runs the suite under `tools/guard.sh` and passes only when every test file runs, with no
failures, errors, skips or unexpected successes.
`tools/run_g.sh RUN_DIR` runs the script on `tablea2.csv` and compares the SHA-256 of the cleaned CSV, the
verification log, `possible_typos.csv`, `cleaning_summary.csv` and the prefilter dump with the baseline in
`archive/evidence-2026-12-06-edge-cases/G/hashes.txt` (local-only: `archive/` is git-ignored, so a fresh checkout has no
baseline). It also checks the run's memory peak, that every edge case holds in the run (`tools/check_edge_cases.py`),
and that the run's `edge_decision_matrix.csv` equals `docs/data/edge_decision_matrix.csv` byte for byte.

## Charts

The local-only, git-ignored `archive/charts/basic_apr_charts.py` generates the matplotlib PNGs from the cleaned APR data, written beside the script in `archive/charts/`. Color scheme is colorblind-friendly (blue, orange, purple, gray).

## Layout

- **`data-cleanup/`** — `tablea2_parsefilter_repair.py`, the cleaning script; `apr_data.py`, the shared loading code the maps use; and `reference/`, the reviewed decisions and HCD's data dictionary.
- **`archive/charts/`** — local-only archived `basic_apr_charts.py` and its PNG output (both are git-ignored; available only in this checkout).
- **`maps/`** — `build_maps.py`, the map exporter, and `reference/jurisdictions.geojson`, the historical geometry and population reference.
- **`docs/`** — `index.html` (housing map), `cleaning.html` (methods guide), guide images in `assets/`, the edge cases in `data/edge_decision_matrix.csv`, and
  generated map data in `data/releases/2018-2025/`.
- **`tests/`** — the unittest suite and its fixtures.
- **`tools/`** — `guard.sh` (runs a command under a memory limit); `run_t.sh`, `run_g.sh` and `check_edge_cases.py` (the
  checks above); and `page/` (`build_page.py` and `body.md`, which generate `docs/cleaning.html` from a `run_g.sh` run).
- **`.github/workflows/maps-pages.yml`** — publishes `docs/` to GitHub Pages.
- **`tablea2.csv`** — raw HCD APR export (git-ignored input); place it at the repo root.

## Dependencies

`requirements.txt` installs the project's Python dependencies: **pandas**, **numpy** and **pyarrow** for data work; **hypothesis** for property checks; and **matplotlib** for charts. Everything else it uses is in the Python standard library.

```bash
pip install -r requirements.txt
```
