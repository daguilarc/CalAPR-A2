# CalAPR-A2

California HCD [Annual Progress Report (APR)](https://data.ca.gov/dataset/housing-element-annual-progress-report-apr-data-by-jurisdiction-and-year) Table A2 parsing, repair, and charts.

Project pages: [Housing map](https://daguilarc.github.io/CalAPR-A2/) · [Data-cleaning methods](https://daguilarc.github.io/CalAPR-A2/cleaning.html).

The data-cleaning guide walks through the Python script with flowcharts, explains repairs using original APR submissions provided by HCD, date and reporting-year rules, and deduplication, and compares excluded rows with the cleaned data. It includes a before/after chart and recommendations for improving APR data quality.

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
column names, and labels. It does not run another repair pass for a nondefault
input. The source CSV is not committed or fetched by the page. The builder now
targets `docs/data/releases/2018-2025/` for `maps.geojson`, `map_data.json`, and
`provenance.json`. The checked-in page uses the 2018–2025 release in that
directory.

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
  ACUTELY_LOW columns when present; 52-column inputs retain their VLOW values.
  The Low, VLI+, and Moderate deed-restricted selections use reported deed-
  restricted columns; they exclude non-deed-restricted units and the earlier
  undifferentiated ELI field. Deed-restricted units sum Low, VLI+ and Moderate.
  Demolition allocation is unavailable for
  income tiers. Housing defaults to Five or more units. All choices apply
  independently of housing type/program. The default is **All Income + No Deed Restriction**.
  **Extremely low (Deed-restricted)** separately sums reported EXTREMELY_LOW
  deed-restricted columns for the selected stage; it excludes non-deed-restricted
  units, ACUTELY_LOW, and stage-less ELI. **All Income + No Deed Restriction**
  retains the existing net-of-demolitions measure. **None (No Deed Restrictions)**
  separately sums reported non-deed-restricted tiers and above-moderate units.
  **None (No Deed Restrictions)** sums reported VLI+, Low and Moderate
  non-deed-restricted columns plus above-moderate units separately for each stage.
  It excludes stage-less ELI and uses reported counts without demolition allocation;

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

Place the raw HCD export, `tablea2.csv`, at the repository root before running the cleaning pipeline; a fresh checkout does not include this input. The chart script runs cleaning automatically when its default cleaned CSV is missing. An explicit existing cleaned CSV input is read without another repair pass.

## Data cleaning

`data-cleanup/tablea2_parsefilter_repair.py` parses and repairs the raw APR CSV export (`tablea2.csv`, at the repo root) and reconciles truncated/malformed rows against the source `*.xlsm` workbooks that live beside it in `data-cleanup/` (`Bell2019.xlsm`, `Bell2023.xlsm`, `Campbell2024.xlsm`, `Ceres2020.xlsm`, `Colfax2021.xlsm`, `Hesperia2022.xlsm`, `Hesperia2023.xlsm`, `Hesperia2024.xlsm`, `Irvine2022.xlsm`). It performs structural quote repair, date/year validation, deduplication, and XLSM-backed recovery of truncated rows. Before appending a workbook record with no exact CSV match, it screens for possible duplicates against original and updated CSV rows and other proposed additions. Possible duplicates and records with insufficient identifiers are held for review in `ambiguous_truncated_repair.csv`; the screen does not automatically update another record or merge records.

The current run kept 887,651 rows. It removed one Hemet 2025 copy for project B2404-095 at 5343 Amaryllis Street because its two parcel fields contain `22197` while an otherwise identical row contains `460-410-004` in both fields. The diagnostic preserves both values.

Outputs, all written to the repo root:

- `tablea2_cleaned_parsefilter_repair.csv` — the cleaned dataset the charts read.
- `matched_truncated_repair.csv`, `unmatched_truncated_repair.csv`, `ambiguous_truncated_repair.csv` — truncated-row recovery diagnostics.
- `date_year_mismatch_rows_parsefilter_repair.csv` — rows dropped for date/year validation.
- `date_excluded_phase_comparison_parsefilter_repair.csv` — legacy phase comparisons with retained rows; this diagnostic does not restore excluded rows.
- `date_recovery_review_parsefilter_repair.csv` — legacy, partial-cohort review evidence. Its earlier 8,642 `strict` stage events (6,470 excluded rows) and 2,991 single-stage `broader` leads cover selected cohorts, not all excluded phase events. Status meanings: `strict_unique_link` is a unique retained tracking-ID match for the stage; `exact_retained_candidate` is an exact stage date/count/year match on broader project identity; `competing_stage_evidence` means a retained or excluded competing stage was found without an exact retained match; `date_only_no_strong_link` means that screen found no strong link. This legacy sidecar is a lead for source review, not an approved correction; it does not restore excluded rows to the cleaned data or map.
- `date_excluded_phase_evidence_ledger_parsefilter_repair.csv` — one record per active milestone in an excluded row, with invalid phase data kept visible. Exact-year coverage remains the strict match used by the existing row classes. Two additional fields support a separate, broader source-review screen: `report_year_disagreed_retained_row_ids` lists retained candidates whose only competing reason is that their reporting year differs from the phase-date year; `row_all_active_milestones_have_candidate` is true only when every active milestone has a valid source event and a retained date/count candidate, regardless of reporting-year agreement. Neither field changes the exact-year result or restores a row. In Hemet, raw `JURS_TRACKING_ID` values `SFR` and `ADU` are category labels, not unique tracking identifiers: the new ledger preserves their normalized display values but does not use them to create tracking-ID links or address-conflict evidence. Parcel-and-address evidence remains independent. This ledger-only rule does not rewrite source values, cleaner deduplication, or the separate legacy comparison and recovery-review diagnostics.
- `date_excluded_candidate_pair_comparison_parsefilter_repair.csv` — one row per unique excluded/retained pair linked by any exact or competing phase. It lists all linked phases and their existing reason tags, literal differing source fields and values, plus active milestone date/count literals that pass the existing phase parser. `YEAR` is included in every source-field comparison. The two date/year flags describe the literal differences only; neither selects a winner or authorizes a correction.

  In the current regenerated run, 19,082 excluded rows have exact candidates for every active milestone, 7,011 have candidates for some but not all, and 5,960 have no exact candidate for any milestone (1,337 with competition/conflict leads and 4,623 with no credible link under the named rules). A separate review of the 8,348 partial-exact or competition-without-exact rows found 5,333 with a candidate for every active milestone when reporting-year equality is ignored. The other 3,015 have 3,750 milestones without such a candidate. These are candidate-coverage figures, not confirmed duplicates or corrections; the 4,623-row no-link cohort is outside this broader candidate cohort. Invalid source events remain visible in the ledger but cannot count as supported candidates; blank and zero counts are not active milestones and are omitted from milestone summaries. Source review must decide which records to check before any correction. The ledger does not change cleaned rows or reporting `YEAR`. The current raw export has 1,229,058 nonblank milestone dates. After structural CSV repair, the previous export had 1,032,504 nonblank milestone dates; both paths reported zero invalid dates and zero parser disagreements. No parser change is part of this work. Distinct milestones on one retained row stay distinct, and reused IDs without APN or address support are informational only. The two earlier phase comparison/review files remain separate legacy diagnostics.

  The address-variant screen is limited to the partial/competition target cohort and events with neither an exact nor a year-only ID. In the current run, that cohort had 3,015 rows and 3,750 uncovered events; 287 events across 248 rows had variant evidence; 233 rows had all their remaining active milestones candidate-linked, involving 151 retained rows. The 290 evidence edges comprise 192 normalized-same-address links, 92 explicit one-unit-suffix-missing links (including 19 explicit `#`-suffix links), and 6 bare nondirectional-letter-suffix links. The independent `#` audit found 13 distinct unit/permit IDs and 13 retained ordinals in Rolling Hills, with no collapse. These are distinct address observations and review leads, not confirmed duplicates or date corrections. The expanded screen still left 2,782 rows with at least one event without a candidate (3,463 events). No safe raw-date correction is established: 12 raw candidates have conflicting valid dates. Twenty raw-review events were selected from the earlier 3,773-event target: 17 credible excluded-event leads and three weak parcel/address cases. These remain distinct from the address-variant totals. The output uses the existing address-conflict reason, preserves prior fields, and does not change cleaned rows or ledger classifications.
- `overwide_rows_parsefilter_repair.csv` — records wider than the header whose extra fields were not all `NULL`; they are not loaded.
- `workbook_rows_missing_from_public_csv.csv` — written by `data-cleanup/workbook_rows_missing.py`: workbook Table A2 rows (an identity part, positive A2_6/A2_9/A2_10 units, passing the date rule for the file-name year) that no public `tablea2.csv` record of the same jurisdiction and year accounts for (same tracking ID, housing type, tenure and address; with no ID, APN and address; matched as a multiset). Every workbook column plus `_workbook` and `_excel_row`.
- `reconstructed_rows_parsefilter_repair.csv` — every row whose columns were rebuilt or lost by the repair, with the columns affected.
- `dedup_collapsed_pairs_parsefilter_repair.csv` — every removed duplicate that differs from its kept partner. `kind` is `key_duplicate` (collapsed on the dedup key, differs in other columns; the first copy is kept), `blank_id_copy` (a row with a blank or N/A-like tracking id removed because an identified row equals it in every other column; the only difference listed is the tracking id), or `malformed_apn_copy` (the unique Hemet pair above; only APN and PRIOR_APN differ). The regenerated file has 4,137 `key_duplicate`, 5 `blank_id_copy`, and 1 `malformed_apn_copy` record.

The module docstring documents the full pipeline order, the stable identity key, XLSM lookup order, and the upsert/ambiguity rules. [The cleaning explanation and flowcharts](docs/cleaning.html) describe the same flow.

## Pandera validation

From the repository root, validate the default raw and cleaned CSV inputs and
write the JSON report to `data-cleanup/p2_validation_report.json`:

```bash
python3 data-cleanup/run_form_schema_p2.py
```

The command checks both files for 2018–2025 against rules that can be read
clearly from the pinned HCD Table A2 data dictionary. The dictionary explains
how to fill out the reporting form; it is not a complete list of every value
in exported CSVs. The checks cover declared field types and clearly specified
allowed values. They do not infer requiredness, cross-field rules, or
historical applicability from dictionary prose. Exact observed CSV export
codes are recorded separately without assigning them a meaning. For example,
`HISTORIC_SITES=0` is recorded for 2018–2024 and reported outside unmatched
checks; 2025 remains monitored against the dictionary rule. The JSON report
gives each file's per-year results, checked and skipped dictionary fields,
unmatched violations, separately recorded export codes, and sampled failed
cells. In the historical validation snapshot, 927,020 public rows and 887,652 cleaned rows
were checked; there were 3,184 and 3,082 unmatched cell/rule checks,
respectively. The current regenerated cleaned file has 887,651 rows; these
validation counts have not been rerun against it. The report exits 0 when no unmatched violations or input errors
are reported, and 1 otherwise. A failed check is a reported cell/rule
violation, not a conclusion that the entire row or housing record is wrong.

## Tests

Run the focused workbook-append safeguard tests from the repository root:

```bash
python3 -m unittest discover -s tests -p test_append_safeguard.py
```

## Charts

The local-only, git-ignored `archive/charts/basic_apr_charts.py` generates the matplotlib PNGs from the cleaned APR data, written beside the script in `archive/charts/`. Color scheme is colorblind-friendly (blue, orange, purple, gray).

## Layout

- **`data-cleanup/`** — `tablea2_parsefilter_repair.py`, the data-cleaning entry point, plus the nine `*.xlsm` source workbooks it reads.
- **`archive/charts/`** — local-only archived `basic_apr_charts.py` and its PNG output (both are git-ignored; available only in this checkout).
- **`maps/`** — `build_maps.py`, the map exporter, and `reference/jurisdictions.geojson`, the historical geometry and population reference.
- **`docs/`** — `index.html` (housing map), `cleaning.html` (methods guide), guide images in `assets/`, and generated map data in `data/releases/2018-2025/`.
- **`tests/`** — `test_append_safeguard.py`, the focused workbook-append safeguard tests.
- **`tablea2.csv`** — raw HCD APR export (git-ignored input); place it at the repo root.

## Dependencies

`requirements.txt` installs the project's Python dependencies: **pandas**, **numpy**, **pyarrow**, and **openpyxl** for data work; **pandera** for form-derived schemas; **hypothesis** for property checks; and **matplotlib** for charts. Everything else it uses is in the Python standard library.

```bash
pip install -r requirements.txt
```
