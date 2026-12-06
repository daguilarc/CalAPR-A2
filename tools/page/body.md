<div class="hero">

<h1>How to (mostly) clean California's housing data</h1>

<h2 id="background">Background</h2>

In 2017, Governor Jerry Brown signed [SB 35](https://leginfo.legislature.ca.gov/faces/billNavClient.xhtml?bill_id=201720180SB35) and [AB 879](https://leginfo.legislature.ca.gov/faces/billNavClient.xhtml?bill_id=201720180AB879), requiring local governments to collect and submit data on housing development approvals in Annual Progress Reports to the state's Department of Housing and Community Development. This data is remarkably granular, reporting a variety of features on a per-project basis. Prior to HCD's publication of the APR data, there was no publicly available repository of such data for the whole state. One would have had to slog through inconsistent databases maintained by local governments to get even half of this data.

The APR tables are a landmark achievement for a state regulatory agency, but as I began to work with it, I began to hear anecdotally from other researchers that the data was unreliable, with some opting to use private data brokers instead. I soon learned why.

Another researcher suggested that I calculate construction rates for each jurisdiction, net of demolitions, because new housing developments may include demolitions of existing residences, especially for single-family homes. This seemed simple enough, but once I tried, I found some jurisdictions inexplicably reporting large negative numbers. Upon closer inspection, some demolition counts on specific rows included numbers like "2018" or "2024," which is to say, years obviously being sliced and diced into the wrong column. This finding sent me down the deep rabbit hole from which this project emerged.

To make a long story short, the reason for these data quality issues boiled down to specific ways that Microsoft Excel spreadsheets were converted to comma-separated values (the CSV format). The public Table A2 CSV contained quote and escape-character errors that disrupted parsing or put values in the wrong columns. HCD fixed them in its 2025 data round; [section 7](#history) tells that part of the story.

While what follows is a fairly dry technical memo, we should always keep the human stakes for this work in mind. As of my writing this, California has the highest share of its homeless population living unsheltered of any state in the nation ([63.5% in January 2025](https://www.kff.org/other-health/state-indicator/estimates-of-people-experiencing-homelessness-by-sheltered-status/), from [HUD's 2025 Annual Homelessness Assessment Report](https://www.huduser.gov/portal/datasets/ahar/2025-ahar-part-1-pit-estimates-of-homelessness-in-the-us.html)). An estimated 181,934 Californians were homeless in January 2025 ([state fact sheet on HUD's 2025 count](https://endhomelessness.org/wp-content/uploads/2026/06/CA-2025-PIT-Data-Fact-Sheet.pdf)), about 46 of every 10,000 residents of a state of 39,529,000 ([Department of Finance, January 1, 2025](https://dof.ca.gov/Forecasting/Demographics/estimates-e1/)). The state's housing shortage has been a source of national embarrassment and international mockery for many years. For decades, its construction has been outpaced by its population growth. The Legislative Analyst's Office estimated that the state should have built 70,000 to 110,000 more homes than it did in each year from 1980 to 2010, and in the 2010s California added 3.2 times as many people as housing units ([PPIC](https://www.ppic.org/blog/new-housing-fails-to-make-up-for-decades-of-undersupply/)). In the six years to January 2025 it built 677,000 homes while gaining only 39,000 residents, yet vacancy rates did not rise ([PPIC](https://www.ppic.org/blog/has-adding-more-homes-than-people-eased-californias-housing-crisis/)). The lag is a direct hindrance on new household formation, by definition. (A household is defined by living in a house.) New housing construction, particularly in urban cores that reduce transportation costs and greenhouse gas emissions, will make the difference for many households between living with or without a roof over their head, in or outside of California.

The state's regulatory agencies are going to great lengths to enforce new policies and analyze their effects, so it is critically important that they are not flying blind with unreliable data. I believe we can fix this, and that doing so will matter.

APR rows typically report homes at three stages: entitlement approval, building-permit issuance and completion. One row can report homes at more than one stage, so adding stage counts does not give a count of distinct homes.

<p class="source"><a href="https://www.hcd.ca.gov/apr">Annual Progress Reports</a><br><a href="https://github.com/daguilarc/CalAPR-A2/blob/main/data-cleanup/tablea2_parsefilter_repair.py">Full Python cleaning script</a></p>

</div>

<div class="snapshot"><div class="stat"><strong>{{written}}</strong><span>rows in the cleaned file</span></div></div>
<p class="snapshot-note">Data: HCD's Table A2 export of November 19, 2026 ({{total}} rows). Last run: {{run_date}} · This is a work in progress; I cannot guarantee accuracy of any output.</p>

## 1. Cleaning steps {#pipeline}

First, run `python3 data-cleanup/tablea2_parsefilter_repair.py` from the GitHub repo. The script reads `tablea2.csv` and the reviewed decisions in `data-cleanup/reference/`, and writes the cleaned CSV, a list of possible typos, a cleaning summary and the edge decision matrix to the repository root.

The script checks the file's structure, checks the export against HCD's data dictionary, counts each stage in the year of its date, removes duplicate rows, and checks the cleaned rows against the dictionary again. With `--verify-log`, every change it makes is listed in a verification log, with the row's position in the export.

{{FLOW_MAIN}}

{{X_main}}

### Reading the file

Before it reads anything, the script checks the file's structure: every record must have the header's 69 fields, and the text must be UTF-8 with no NUL byte and no carriage return inside a field. If any record fails, the script stops and names its line rather than clean a damaged file. All {{total}} records of this export pass.

The script then reads every column as text. Only a blank cell and the export's `NULL` marker are missing; a literal `N/A`, `NA`, `None` or `null` stays as written. The reporting year and each count column whose values are all whole numbers, with the same text before and after conversion, are converted to integers (40 columns in this export). A column that holds a literal token such as `N/A` stays text as a whole; the token is never turned into 0. A row whose reporting year is not a whole number is removed as an invalid reporting year. `DENSITY_BONUS_TOTAL` stays text because some of its values are decimals.

{{X_load}}

## 2. Date and reporting-year checks {#dates}

I started out with a method advised by HCD's APR team: match each row's stage dates to its reporting year, so that housing activity is counted in the year it occurred, and drop the rows where they disagree. Relying on this method alone leaves out a considerable portion of valid data. It drops a whole row when its first parseable date (permit, then entitlement, then completion) falls in another year, even when that stage happened and is reported nowhere else, and it cannot tell a stage reported again in a later year from a new one. [Section 6](#diagnostics) compares the two.

For each stage that reports homes, the script compares its date with the row's reporting year.

A stage dated outside the row's reporting year is not counted on that row if the same home's stage is counted from another row; otherwise it is counted on its own in the year of its date if that year is 2018–2025, and not counted if it is not. A row with no counted stage is removed. A stage dated in the reporting year is counted there; when two reports each date the same home's stage in their own year with the same count, it is counted once. A stage with a missing date, or a date from which the script cannot extract a year, is counted in the reporting year unless another year's report dates the same home's stage with the same count.

To be clear, I think HCD's initial recommendation to filter by matching stage dates to the reporting year is sound. Cities and counties are not giving us useful information about permitting and construction of new housing if they count a project stuck for several years between entitlement and permitting as a new entitlement during each of those years.

Many jurisdictions' reports list permits and completions from earlier years again. The pattern is general rather than a feature of any one city.

Counting each home in the year its stage happened keeps the same permit from being counted again in a later year's report.

We do not know why the years may not match in a given project submission. I do not count a stage in a reporting year that its date does not support. Reviewing individual submissions would help establish whether the dates or the reporting year need correction.

It is a good idea to omit inaccurate information; it is better to prevent inaccuracies in the first place if the data is worth collecting. Server-side validation could flag discrepancies between stage dates and the reporting year for follow-up and correction before the data are published.

{{FLOW_DATE}}

In this export the script moves {{relocated}} stages ({{relocated_units}} homes) into rows of the year of their date. It leaves {{blanked}} stage cells ({{blanked_units}} homes) uncounted on their own row: {{owned}} because the same home's stage counts on another row, {{once}} because two reports date the same home's stage in their own years with the same count, {{out_window}} because the date falls outside 2018–2025, and {{blanked_other}} under narrower rules that `cleaning_summary.csv` counts one by one.

{{X_cells}}

{{X_offyear}}

{{TRUTH}}

The date parser extracts a year from a leading `YYYY-MM-DD` date (at least ten characters, so `2020-03` gives no year) or a three-part slash string ending in a four-digit year. It does **not** validate the full calendar date. Numeric reporting `YEAR` must be one of 2018–2025.

## 3. Removing duplicate rows {#deduplication}

The script compares whole rows. It removes a row that equals another in every column except latitude, longitude, standardized address and score ({{identical}} rows), or in every one of those columns but one that is missing in it, blank or a token such as `N/A` ({{blank_copies}} rows: {{blank_field}} with a missing field and {{blank_id}} with a missing tracking ID). It merges two rows describing the same home in the same reporting year that differ only in one stage date ({{one_date}} rows, plus {{d1t}} where the two dates differ by one character, a likely typo). It also removes {{malformed_apn}} reviewed Hemet row whose APN is malformed, a copy of a row with the intact APN. It keeps identical rows that have no permit number and no street address with a house number, because nothing shows they are one home, and flags them ({{unlabeled}} rows). When several rows carry the same home's stage with the same count, the script counts it once.

Rows that differ in any compared column stay apart. Two accessory dwelling unit permits on one San Diego lot, PMT-3201619 and PMT-3201620, each for 2 homes issued 2023-11-20, stay two rows because their tracking IDs differ.

The script treats an Assessor's Parcel Number (APN) or tracking ID that reads N/A, NA, None or NULL, in any case or punctuation, as missing information rather than an identifier. The text stays in the cleaned file. A row with a missing ID is removed only when every other compared column equals an identified row's.

A project that is genuinely entitled, permitted, and completed in the same year (a miracle, perhaps, but one can hope!) would be counted as such.

A row the script removes as a copy can differ from the row it keeps in the ignored columns, a blank column or a stage date; the kept row's values survive. With `--verify-log`, each removal is listed in the verification log.

{{X_ignored}}

{{X_tokens}}

{{X_dedup}}

Some cases cannot be settled by these rules alone. For those, I had to review manually and compare with similar rows, as well as online research on permit records and real estate listings, to develop heuristics to disambiguate with a "high likelihood" (or really, just acceptable likelihood) of being correct. Each such case is an edge case: {{edge_cases}} of them, settled by the principles at the end of [section 4](#rules) and applied by Rule 4. The script reads them from `data-cleanup/reference/edge_cases.json` and writes them out as [edge_decision_matrix.csv](data/edge_decision_matrix.csv), one row per record an edge case counts or leaves out, the edge case's number repeating; each row gives the case's category, the record, the count and year it publishes, the decision and its evidence, and the source URL where the case cites one. While I decided to keep this as a CSV file, to stick to one format here and keep it readable in a spreadsheet, it's easier to have the script run it using JSON, which can hold all of a case's instances in one entry, while a CSV represents each instance as a separate row. Cases that Rule 9's one-home-two-years branch settles on its own ({{once_kept}} stages, holding {{once_kept_units}} homes, counted once in this export) are rule outcomes, not edge cases, and are not listed.

## 4. Rules {#rules}

This section states what the script does, in the order it does it. Each rule starts with its condition. What is nested beneath it is checked in the order the code checks it. Numbers in a rule's list follow the code's order, except in Rule 3, where 3.2, 3.1, 3.3 and 3.8 are worked out (in that order) before any pair is compared. Code comments cite a rule by its number; other labels in them (such as P2 to P8 for the pipeline's stages) are internal. The script reads no online source; its only reviewed inputs are the files in `data-cleanup/reference/`. Edge cases are numbered in hexadecimal and rules in decimal.

The rules run in this order. Rules 1 and 2 prepare the rows and dates, Rule 3 decides which records are one unit, Rule 4 reads the edge cases, Rules 5 to 7 remove copies and repeats, Rule 8 handles stages with no date, Rule 9 decides which year each stage counts in, Rule 10 keeps a project row and its unit rows from counting one event twice, and Rules 11 to 13 remove empty rows and write the files.

### Rule 1. Reporting year
<!-- was R5; nested: none. The same row's stage-date window (2018–2025) is applied inside Rule 9 -->

A row whose reporting year is not a whole number from 2018 to 2025 is removed, and each of its stages that reports homes is logged as removed.

- The check reads only the row's `YEAR`.
- A removed row takes no part in any later rule.
- On this export the check removed no rows: all {{total}} rows have a reporting year from 2018 to 2025. The only 2018–2025 limit that removes anything on this export is the one on a stage's own date, in Rule 9.

Evidence: the export's reporting years run 2018 through 2025 and no others.

<p class="source">Code: <code>apply_stage_rules</code>, <code>materialize</code>, <code>VALID_YEARS</code>.</p>

### Rule 2. Impossible stage dates
<!-- was Dates; nested: C6-24 -->

A stage date that the reviewed date file lists is read as the date the file gives for that cell, for the purpose of the year the stage counts in. The cell keeps the date as entered.

- The file names each cell by its jurisdiction, year, stage, entered date and identifying columns. On the repository's export, an entry that matches no cell, or more than one, stops the script.
- The reviewed reading applies only to a cell with a positive count and a readable date.
- Wherever Rules 3 and 9 ask whether two rows' stages have the same date, they compare the reviewed reading. Rules 7 and 10 use the date as entered.
- Each use is logged in `possible_typos.csv`, with the date as entered and the reading.

Evidence: the file holds {{interpreted}} readings, one for each stage date later than the export itself. 19 are read as the filing year; 3 are not. No rule rewrites a date.

<p class="source">Code: <code>load_date_corrections</code>, <code>match_corrections</code>, <code>interpret_dates</code>, <code>apply_stage_rules</code>, <code>build_cells</code>.</p>

### Rule 3. One unit or two
<!-- was R2; nested: Addresses, C6-12, C6-19, APN, C6-10, R2a, C6-8, J3, S1-3, C6-2, C6-14, C6-13, C6-25, C6-26, C6-11, C6-16 -->

Two records of one jurisdiction and county are compared when they share a permit number, a project-name id or an address block. The comparison gives one of four results. The pair is one unit when the records are linked and nothing differs. It is near-unit when they are linked and differ only in housing category, tenure, permit number, parcel or unit suffix. A near-unit pair is two units when there is evidence of two. A pair that is not linked is unrelated. Rule 7 uses one-unit pairs, and Rule 9 uses one-unit pairs and near-unit pairs with no evidence of two.

3.1. Before any pair is compared, the script finds the project numbers. A permit id that appears on two or more different street addresses in one filing of a jurisdiction is a project number in every filing of that jurisdiction. Two addresses that differ only in their street suffix and share a parcel count as one address. Ids that are equal in either form are one id, and only ids with the same letters-only prefix join. Ids read from `PROJECT_NAME` (3.8) are counted in the same census. A project number is not a permit number and is left out of every permit comparison.

3.2. Before any pair is compared, the script finds the jurisdictions in which a letters-only code inside a hyphenated id is a record-type label. A letters-only word between two numbers (as in `PDS2020-RESPRI-000289`) is part of the permit number. It is dropped only where ids that differ in that code alone share a street address in the jurisdiction.

3.3. A permit number is read from the tracking id. The field is split on `;`, `/`, `&`, `:`, `|`, line breaks, `AND` and commas that are not thousands separators, and on spaces between two id-like words. In each part, letters-only words and a letters-only prefix are dropped, zeros that lead each run of digits are dropped, and a leading year of 2018–2025 (two or four digits) is written as four digits. A part is not a permit number if it is a missing token, a placeholder (`SFR`, `ADU`, `99999`, `0`), a unit designator with up to three digits (`Bldg 4`), a date, exponent text, or has no digit. A tracking id that is a date is missing.

3.4. The two addresses are compared. Different street addresses are different units, whatever the permit numbers and parcels say. Addresses agree when the house number and street agree. A missing suffix or locality on one side still agrees, a unit designator on one side only agrees, and different designators agree on the street but not on the unit.
- A notes cell that holds only a unit or building designator is read as that record's designator when its address has none and the other record has one.
- Records at different unit designators are two projects, and they join no cells. A range (`#101–312`), or a designator that is the other with the house number in front (`#A` and `#206A`), reads as if neither record had a designator.

3.5. The parcels are compared. The `APN` and the `PRIOR_APN` of each record are its parcel values, read as digits with leading zeros ignored and a trailing `000` or `0000` tolerated. A blank, all-zero, placeholder or token value is missing. Parcels are equal when any value of one matches any of the other. Parcel agreement alone never links two records; it only counts as a difference or an agreement once they are linked by address or permit.

3.6. The permit numbers are compared. They are equal when one number of one record equals a number of the other, different when none does, and missing when either record has none.
- A letters-only prefix difference on the same number counts as formatting only when the two records have the same street address with a house number (or differ in a missing suffix or locality with the same direction) and the same valid parcel. Everywhere else a different prefix is a different series.
- Two id sets that share a number, where each side also holds a number the other lacks, are different. This holds within one filing. Across filings it holds only when both records report one stage with different dates, or when some filing holds the differing numbers as separate records.
- If the numbers are different, the records are in different filings, their addresses agree, they have the same housing category, they share a stage, every stage both report has the same date and count, and one number is one inserted, deleted or substituted character from the other, the numbers are read as equal. This does not apply if any filing holds both numbers, or holds at that address a third number one character from either. The difference is logged in `possible_typos.csv`.
- If either record has no permit number, an id read from `PROJECT_NAME` (3.8) can make the numbers equal and never different.

3.7. If the addresses differ only in the street suffix, the permit numbers are equal and the parcels are equal, the script reads one address with a suffix entry error and logs it. The misspelling `CICLE` is read as `CIRCLE` and logged.

3.8. A word of a `PROJECT_NAME` with a letter and at least three digits is a permit id, unless it is digits followed by `SF`, `SQFT` or `SQ FT`, or the start of the record's own street address. Words such as `R-2` and `MU-2`, and a project name that is blank or a missing token, are not ids and never link records.

3.9. Two records are one house entered twice, and their permit numbers are not a difference, when all of these hold: the addresses agree with a house number and no differing unit designators; the housing category is the same; they share a stage event (the same stage with the same date and a count of 1 on both); and each has a permit number, leaving out project numbers, ids that are the record's own street address and ids shaped like a parcel number. Then one of these holds.
- One record's numbers are all planning or zoning case formats of the jurisdiction (listed in `data-cleanup/reference/planning_prefixes.json`) and the other's all building permit formats. The pair may not hold a stage that both report with different dates or counts, unless the two records share a completion event (the same completion date, count 1 on both).
- The two records are in one filing, hold equal sets of permit numbers (every number of each is in the other), and do not hold a stage that both report with different dates or counts (again unless they share a completion event). Their notes and project names must not name different scopes (a JADU against an ADU, different square footage, an addition against new construction), their notes must not both be non-blank and different, and attached housing (`SFA`, `2 TO 4`, `5+`) must not be on different valid parcels.
When one holds, every column of the two records that differs, present on both, is logged in `possible_typos.csv` as entered, in `YEAR`, `APN`, `PRIOR_APN`, `STREET_ADDRESS`, `JURS_TRACKING_ID`, `PROJECT_NAME`, `TENURE`, `NOTES` and the three stage dates.

3.10. Evidence of two units, added in this order: the permit numbers are different; the two addresses are both intersections without a house number and their valid parcels differ; the records are in one filing (unless 3.9 applied).

Evidence: reviewed examples. Chino 4841 Gettysburg Ave and 12683 Russell Ave share a parcel and the permit `B22-0591` but have different addresses, so they are two units. Pacifica `BP 49113-18` and `49113-18` at one address are one permit. Albany 1109 Evelyn (`20-056` and `20210215 A`) is one house with a planning case and a building permit. Oxnard 523 Devonshire Dr carries planning cases `23-131-44` and `23-131-45` on one permit and is two units. Indian Wells 46235 Amethyst Dr (`-604`, `-605`, `-606`) is three buildings, and its permit numbers stay different.

<p class="source">Code: <code>build_row_identity</code>, <code>relate</code>, <code>build_context</code>, <code>_record_type_codes</code>, <code>permit_key</code>, <code>_token_forms</code>, <code>permit_relation</code>, <code>_compare_addresses</code>, <code>_effective_addresses</code>, <code>parcel_relation</code>, <code>_permit_one_char_apart</code>, <code>_project_name_key</code>, <code>_entry_rule</code>.</p>

### Rule 4. Edge cases
<!-- was S1-10; nested: S1-11, J2. Also stands in for the former pair verdicts, count-from and each-row entries, which no longer exist -->

A case in `edge_cases.json` that the rules above do not decide is settled by hand and decides its records' stage cells. Each edge case has an id, a category (high-likelihood, research or as-reported), a decision, evidence, any source URLs and its records. A record names a row of the export by position, a stage, the count it publishes (0 means the stage is not counted) and the year it counts in. A running total also gives the count as filed and the income tiers it publishes (Rule 12).

4.1. The file is checked when it is loaded. Every record must name a stage, a whole count of 0 or more, and, when counted, its year. A record with a filed count must publish a count above 0 and below the filed count, with its tiers. No record's stage may appear in two edge cases. A failed check stops the script.

4.2. The cases are applied to the records of each jurisdiction. A record whose row holds no cell at its stage stops the script, and so does a counted record whose entered count is not the count the case gives (the filed count for a running total).

4.3. A record with a count above 0 is counted.
- It is never removed as a repeat of an identical row (Rule 5), for any of its stages.
- It is not merged by the one-date rule (Rule 7) with another such record. If only one of a pair is such a record, it survives the merge.
- Its cell counts in its filing year if the cell is in-year and the case's year is the filing year, and otherwise in the case's year. This replaces what Rule 9 decided for the cell, and it is applied again after Rule 10. The case's year is not checked against 2018–2025.

4.4. A record with a count of 0 is not counted at that stage. If the case counts another record at that stage, the uncounted cell names it. If the two counts differ, the uncounted count is logged in `possible_typos.csv` as entered; if the two dates differ, the uncounted date is logged the same way.

4.5. The script writes `edge_decision_matrix.csv` from the file (Rule 13).

Evidence: each case's records are rows of `edge_decision_matrix.csv` (one row per record, the case's number repeating), with the case's decision, its evidence and its source URL, and its principles are listed at the end of this section.

<p class="source">Code: <code>load_edge_cases</code>, <code>edge_case_counts</code>, <code>apply_stage_rules</code>, <code>apply_cell_decisions</code>, <code>resolve_rows</code>, <code>_one_date_merges</code>, <code>materialize</code>, <code>edge_matrix_rows</code>.</p>

### Rule 5. Identical rows
<!-- was R3; nested: C6-3. R3's sentence on one-character date typos (D1t) is applied in Rule 7 -->

A row that equals another in every column except `LATITUDE`, `LONGITUDE`, `STD_ADDRESS` and `SCORE` is removed, and the first row in file order stays.

- A record that an edge case counts (Rule 4) is left out of the comparison.
- If the rows carry no permit number and no street address with a house number, none is removed, and each is flagged. The permit number here leaves out project numbers, and an id read from `PROJECT_NAME` counts as a permit number.
- The row that stays is the first in file order, unless a copy's latitude and longitude, both present, repeat in a record of another filing that Rule 3 reads as the same unit; then that copy stays.

Evidence: {{identical}} rows removed and {{unlabeled}} flagged in this export.

<p class="source">Code: <code>resolve_rows</code>, <code>_exact_groups</code>, <code>IDENTITY_IGNORED_COLUMNS</code>.</p>

### Rule 6. A copy with one missing value
<!-- was Copies; nested: C6-1 -->

A row that equals another in every column except the four geocoder columns, and one other column where it has no value, is removed. It merges into the first intact row in file order, and the missing field is logged in `possible_typos.csv`.

- A value is missing when it is blank or a missing token (`N/A`, `NA`, `NONE`, `NULL`, in any case or punctuation). A tracking id is also missing when it has no digit or is a placeholder (`SFR`, `ADU`, `99999`, `0`). An `APN` or `PRIOR_APN` is also missing when it has no digit other than 0 or is `9999999999`.
- A row with no permit number and no street address with a house number (Rule 5) is never removed as a copy.
- A row already removed, or one that is not intact, takes no part.
- One reviewed case is also a copy: the Hemet row for 5343 Amaryllis St. (project `B2404-095`) whose `APN` is `22197`, against the identical row with `460-410-004`. It is removed and logged. This test applies to the 69-column export and runs before Rule 5, on rows Rule 5 cannot reach because they differ in `APN`.

Evidence: {{copies_all}} rows removed: {{blank_field}} with a missing field, {{blank_id}} with a missing tracking id and {{malformed_apn}} Hemet row.

<p class="source">Code: <code>resolve_rows</code>, <code>_hemet_copy_pairs</code>, <code>_missing_value</code>.</p>

### Rule 7. Rows of one filing that differ in a stage date
<!-- was R4; nested: R-2, C6-9. R3's D1t sentence (one-character date typos) is applied here -->

Two rows of one filing that Rule 3 reads as one unit stay two entries, unless they differ in exactly one stage date and nothing else.

- The pair is a one-unit pair, with both rows still present, in the same reporting year, and not both counted by an edge case (Rule 4).
- Exactly one stage's date differs, and every other column except the four geocoder columns is equal: counts, tracking id, notes and income tiers included. Both rows' cells at that stage are dated.
- Neither row is flagged under Rule 5 or has no permit and no street address with a house number.
- No other filing holds the unit as two records, one per date.
- If all of these hold, one row is removed. The survivor is the copy with the date that another filing's linked records agree with. Failing that it is the in-year date, then the first row in file order. A record an edge case counts survives if the other is not. The removal is logged as a one-date merge, or as a one-character typo when the two dates are the same length and differ in exactly one character.
- Rows that differ in a stage date and anything else, or in more than one stage date, stay as they are.
- Two rows of one filing with the same date at a stage and different counts there stay as they are: each is flagged, and at that stage Rule 9 does not treat them as one unit. A row an earlier merge removed is not flagged.

Evidence: {{one_date}} rows merged, plus {{d1t}} where the two dates differ by one character.

<p class="source">Code: <code>resolve_rows</code>, <code>_one_date_merges</code>, <code>select_same_filing_survivor</code>, <code>_matched_later_filing_dates</code>.</p>

### Rule 8. A stage with no date
<!-- was Undated; nested: none -->

A stage with a positive whole-number count and no readable date, on a row whose reporting year is a whole number, counts in the row's reporting year, unless the same unit has a dated copy.

- If a record of the same unit in another filing has a dated cell at that stage with the same count, the undated cell is not counted. The copy it is deduplicated against is the in-year one if there is one, then the earliest filing, then the lowest row.
- Otherwise the cell counts in its filing year and is flagged.
- Either way, it is logged in `possible_typos.csv`. An undated cell takes no part in any other cell's decision in Rule 9.

Evidence: the cells in this export that fit are listed in the verification log.

<p class="source">Code: <code>build_cells</code>, <code>resolve_cells</code>, <code>materialize</code>.</p>

### Rule 9. The year a stage counts in
<!-- was R1; nested: S1-7, S1-8, J1, S2-1, S1-9, C6-15, C6-22, C6-23, C6-6, C6-21, C6-18; also applies R5 (stage-date window), C6-11 (cell merge), C6-19 and C6-24 -->

A stage that reports homes counts in the year of its own date, not in the filing year when the two differ. It is decided per stage, never per row. The stage's date column is its own: `ENT_APPROVE_DT1` for entitlement, `BP_ISSUE_DT1` for building permit and `CO_ISSUE_DT1` (the certificate of occupancy) for completion. Each cell is decided over its unit.

9.1. The unit of a record at a stage. The unit is the records joined to it by one-unit verdicts (Rule 3), after 9.2 and 9.3, plus its direct near-unit neighbours that have no evidence of two. A record that holds no cell at that stage still joins the others through its links.

9.2. A record linked as the same project to two groups of records that are two projects belongs to one of them. Two projects here are two-units, unrelated or different-designator pairs. The record, not each cell, belongs to exactly one, chosen by the first of these that names an owner: the partner sharing its permit number; the same unit designator; the most shared stage events (the same stage, date and count; a reviewed date reading from Rule 2 counts as the date); the same parcel; a one-unit link over a near-unit one; the same housing category; the earliest filing, then the lowest row. Its links to the other groups are dropped, and this repeats until nothing changes.

9.3. No unit holds two projects. One-unit links are taken in the order permit number, unit designator, shared stage events, parcel, then the earliest filing, and a link that would join two groups holding a two-project pair is refused.

9.4. A cell with a count above 1 and a cell with a count of 1 are not each other's copies. Two rows of one filing kept apart by Rule 7 are not each other's copies at that stage.

9.5. A cell with no date is decided by Rule 8.

9.6. A cell dated in its own filing year (an in-year cell) counts there.
- If the unit holds the stage in-year in another filing with a different value, and that filing's count is the same and its date falls in a different year, the home counts once. A permit or entitlement counts in the earlier date year and a completion in the later date year; the lower row breaks a tie. The other cell is not counted, and the kept cell is flagged; the other cell's date is logged in `possible_typos.csv` if it differs.
- If the counts differ, both in-year cells count, and each is flagged.

9.7. A cell dated in another year, where the unit holds an in-year cell of another filing, is not counted. This holds whether the cell's value equals the owner's or differs from it. If the count differs from the owner's, the cell's count is logged in `possible_typos.csv` as entered.

9.8. If no cell of the unit is in-year and the unit's cells hold two or more different values, one copy counts. It is the earliest filing's copy if its date year is in 2018–2025, else the latest filing's copy. If neither year is in 2018–2025, nothing counts and the cells are blank. Within a filing the copy is the one that another filing's value agrees with, else the first. The chosen cell counts in its date year, the others are not counted, and a differing count is logged.

9.9. A cell whose date year is outside 2018–2025 is not counted, and the row keeps its other stages.

9.10. If two or more off-year cells of the unit hold the same value, the earliest filing's copy counts in its date year and the others are not counted. Two cells of one filing count as copies only if they share a non-blank `PROJECT_NAME` or both have a street address with a house number; a placeholder address (a house number made of 9s with five or more digits, or the street text `SEE DESCRIPTION`) never qualifies. Cells of rows flagged under Rule 5 or Rule 7 are not copies.

9.11. If an off-year cell has an off-year near-unit copy of the same value in another filing, the earliest filing's copy counts in its date year and the others are not counted.

9.12. Any other cell counts in the year of its date.

9.13. Where Rule 3.9 joined two records in one filing whose cells hold the same value, the later copy's cell is not counted, but only while the earlier copy's cell counts. A cell keeps every flag the earlier steps gave it.

9.14. Edge cases (Rule 4) are applied after all this, and again after Rule 10.

A stage counted in a year other than its filing year becomes its own row in the cleaned file (Rule 13).

Evidence: in this export {{relocated}} stages are moved into rows of the year of their date, and {{blanked}} stage cells are not counted on their own row: {{owned}} because another filing counts the same home's stage, {{once}} because two reports date the same home's stage in their own years with the same count, {{out_window}} because the date is outside 2018–2025, and {{blanked_other}} for the other reasons of 9.7 to 9.12 and Rules 4, 8 and 10. Reviewed example: Placentia 2234 California St (entitlement entered 2028-07-10, read as 2018-07-10) is one entitlement with the earlier filing's copy.

<p class="source">Code: <code>resolve_cells</code> (<code>decide</code> inside it), <code>_triangle_dropped_links</code>, <code>_j1_choice</code>, <code>_same_filing_copies_qualify</code>, <code>apply_cell_decisions</code>, <code>build_cells</code>, <code>STAGES</code>.</p>

### Rule 10. Project rows and unit rows
<!-- was R7; nested: C6-4, C6-5, C6-7, C6-20, and C6-14 (shared with Rule 3) -->

Where cells of two or more filings share a jurisdiction, county, stage and stage date as entered, and at least one of them has a count above 1 (a project row), the project row and the unit rows of the same project count once: the filing with the largest total counts and the others do not. Only cells that Rule 9 counted take part.

- Cells link when they share a project name (not blank or a missing token), a project number (with the same letters-only prefix, or one with none, or one containing the other, or differing by one letter), a permit id inside `PROJECT_NAME`, a parcel together with the same street name, or a house-number list or range on the same street.
- Only a group that spans at least two filings and holds a cell with a count above 1 is reconciled.
- A group holding two or more project rows is left alone. Then each unit row (count 1) of another filing that shares a permit number other than a project number, or the same unit designators, with exactly one of those project rows is reconciled with that project row. Project rows are never merged with each other.
- Each filing's total is the sum of its cells' counts. The filing with the largest total counts, and its cells are kept. Ties go to the filing with an in-year cell, then the earlier filing. Every cell of the other filings in the group is not counted.
- If a filing that is not kept has a project total smaller than the number of unit rows in the kept filing, the kept filing's cells are flagged and both sets of income tiers are noted in the verification log.

Evidence: reviewed examples. Yuba 2557 River Oaks Blvd repeats four building permits of a five-building, 48-residence project as single homes in 2025, and the project row counts. Chino `B22-0591` has two rows of count 1, which are two units and not a project and its units.

<p class="source">Code: <code>resolve_granularity</code>, <code>_granularity_components</code>, <code>_link_house_numbers</code>, <code>_prefix_compatible</code>.</p>

### Rule 11. A row with no counted stage
<!-- was J4; nested: none -->

A row that has no counted stage after Rules 5 to 10 is removed, even when it carries a demolition count.

- A row with no stage count above 0 is removed.
- A row kept for one stage has its other uncounted stages blanked (Rule 13).
- The demolition columns of a removed row are not written anywhere.

Evidence: {{no_stage}} rows removed in this export.

<p class="source">Code: <code>materialize</code>, <code>_materialize_rows</code>.</p>

### Rule 12. Running totals
<!-- was S4-1; nested: S1-5 -->

Where an edge-case record carries a filed count and tiers, the cleaned file holds the record's published count and tiers in the ordinary count and tier columns. The count as filed goes in the stage's `_FILED` column, and the edge case's id in `CASE_ID`.

- The record's entered count must equal its filed count, and its published count must be above 0 and below it (Rule 4).
- The record must be in the cleaned file at that stage, kept or moved by Rule 9, or the script stops.
- Each tier the record names is written as a whole number; a tier it does not name stays as filed.
- One case id is written as text; several are written as a JSON array, sorted.
- The script writes the numbers the edge case gives. It does not compute the difference between a later and an earlier report, and it does not check whether a tier would go negative. A record whose note begins "left as filed" is counted in a `running_total_left_as_filed` row of `cleaning_summary.csv`, one per year and stage.

Evidence: the worked case is Roseville, Fiddyment Ranch Apartments, 2700 N Hayden Pkwy (edge case 51B). Buildings 2 and 3 are reported completed in 2024 (30 homes each) and again in a 2025 row of 330 homes, so the 2025 row publishes 270.

<p class="source">Code: <code>edge_case_counts</code>, <code>materialize</code>, <code>edge_case_summary</code>, <code>PROVENANCE_COLUMNS</code>.</p>

### Rule 13. What is written
<!-- was Output; nested: Entries, C6-17 -->

The script writes `tablea2_cleaned_parsefilter_repair.csv`, `possible_typos.csv`, `cleaning_summary.csv` and `edge_decision_matrix.csv`.

- The cleaned file has the export's columns in the export's order, then `NO_ENTITLEMENTS_FILED`, `NO_BUILDING_PERMITS_FILED`, `NO_OTHER_FORMS_OF_READINESS_FILED` and `CASE_ID`. It holds every kept row, and one more row for each stage that Rule 9 moved.
- A moved stage's row copies the source row's cells. Its `YEAR` is the year of the stage's date, its demolition columns (`DEM_DES_UNITS`, `DEM_OR_DES_UNITS`, `DEM_DES_UNITS_OWN_RENT`) are 0, and its other stages are blanked.
- A stage that is not counted on a row has its date, count and income tiers blanked there. On a kept row, an income tier that holds a nonzero value on a stage whose count is missing or not above 0 is also blanked.
- The export's `NULL` marker is written as an empty cell.
- No other value is changed, except the running totals of Rule 12.
- `possible_typos.csv` logs, as entered, each date reading, each exponent-notation parcel, each street suffix entry error, each one-character permit difference, each missing field of a copy, each conflict between merged records, each differing count of a cell not counted because another copy of its home counts (Rule 9 and edge cases), each differing date of a copy counted once (9.6 and edge cases), and each undated count.
- `cleaning_summary.csv` counts every change by action, rule, year and stage, the dictionary violations of the export and of the cleaned file, and the running totals left as filed (Rule 12).
- `edge_decision_matrix.csv` has one row per record of `edge_cases.json`, with the edge case's id repeating on each of its records, its old ids, category, the record's identifying columns, stage, count, year, filed count, note, and the case's decision, evidence and URL.
- A cell keeps every flag the rules give it. Flags appear in the verification log and in the summary's counts.
- With `--verify-log` the script writes every change to the verification log, and with `--dump-prefilter` it writes the loaded export with each row's position. With `--edge-cases` it reads another edge-case file.

Evidence: {{written}} rows in the cleaned file and {{typos}} logged values.

<p class="source">Code: <code>materialize</code>, <code>_materialize_rows</code>, <code>write_outputs</code>, <code>summarize_changes</code>, <code>check_dictionary</code>, <code>edge_matrix_rows</code>, <code>edge_case_summary</code>, <code>main</code>.</p>

### Principles for settling edge cases
<!-- was S1-1, S1-2, S1-4, S1-6, S2-2, S2-3, S2-4, S2-5 -->

The rules above are what the script does. Where the rows do not decide a case, it was settled by hand, by high likelihood from the record's other columns and from research, and the decision is an edge case in `edge_decision_matrix.csv`. Some decisions cite these principles by number.

1. Evidence only: a case is settled by its own column values or by online research; no numeric cutoff decides a case (a definition, such as how many digits a unit label has, is not a cutoff).
2. Compare every column of the rows, not dates alone.
3. A demolition and its replacement are not duplicates.
4. Every case is settled; where the rows do not settle it, research comes before a reading of the rows.
5. Different legitimate permit numbers are two homes; the same number, or no number at the same address and parcel, is one home.
6. One address is one house, unless the permit numbers differ (a replacement, where both count); one completion per address, in the certificate-of-occupancy year where the rows show it, else the later year.
7. One permit number is one permit with one issue date; different unit labels are different units.
8. Every pair merged as one home is read once in every source column.

## 5. Output files {#outputs}

After running all of this, the script produces four files in the repository root:

- `tablea2_cleaned_parsefilter_repair.csv`: the cleaned data, {{written}} rows. Its columns are the export's, plus three columns that keep the filed count where a reviewed decision replaced it, and the decision's case ID.
- `possible_typos.csv`: {{typos}} values the script flags as possible entry errors, including conflicts between copies of a row, each logged as entered.
- `cleaning_summary.csv`: the count of every change by action, rule, year and stage, and the data-dictionary violations of the export and of the cleaned file.
- `edge_decision_matrix.csv`: the edge cases, one row per record (Rule 4); the copy in `docs/data/` is the published one.

With `--verify-log`, the script also writes the per-change verification log.

### What this script can and cannot fix

I was reluctant to produce a script that inserted any information that was not already in the original Table A2 CSV, so some data is necessarily lost.

- **Entered values are not corrected.** The script does not correct a value a jurisdiction entered. Where it does not count a stage on a row, it blanks that stage's cells there; where a reviewed decision replaces a count, the filed count stays in its own column. It logs {{typos}} possible entry errors in `possible_typos.csv`. For {{interpreted}} stage dates later than the export itself, it reads the date under a reviewed reading (for example, the filing year) to decide the year the stage counts in, and keeps the date as entered; the stage is then decided like any other, so a reading can still leave it uncounted on its row (another filing's copy counts, or the read year is outside 2018–2025).
- **Stages outside 2018–2025 are not counted.** {{out_window}} stage cells carry a date outside the reporting window and no copy inside it.
- **Dictionary violations stay.** The cleaned file keeps every value that breaks HCD's data dictionary as entered; section 6 counts them.
- **Implausible dates.** Five stage dates in the export are far in the future: building permits issued in 2109 and 2048, an entitlement in 2819, and two dates in 2035. The script reads each as an entry error and counts it under a reviewed reading: 2819 as 2019, 2109 as 2019, 2048 as 2018, and both 2035 dates as 2025.

## 6. Diagnostic statistics {#diagnostics}

As far as I can tell, this extra layer of complexity marginally improved data quality over the originally recommended method. The original date filter method involved checking the first parseable date in permit, entitlement and completion order against the reporting year, excluding rows with no parseable date. On this export it excludes {{orig_out}} of {{total}} rows ({{orig_out_pct}}). The script removes {{gone}} rows ({{gone_pct}}): {{no_stage}} with no stage left to count after the date rules and {{dups}} duplicates. Where a stage is dated in another year, it counts the stage in the year of its date instead of dropping its row ({{relocated}} stages moved into rows of their own year).

{{CHART}}

### Checking against HCD's data dictionary {#verification}

HCD publishes a [Table A2 data dictionary](https://data.ca.gov/dataset/housing-element-annual-progress-report-apr-data-by-jurisdiction-and-year) that lists each field's type and, for some fields, its allowed values. The script turns the parts of it that a computer can read unambiguously into one [Pandera](https://pandera.readthedocs.io/) schema per reporting year: whole numbers, decimals and calendar dates where the dictionary declares them, the score's range, and the allowed values of eight categories. It checks the export as loaded and the cleaned rows, counts the violations by year, column and check in `cleaning_summary.csv`, and changes no value.

The export has {{dict_in}} cells that break the dictionary, and the cleaned file {{dict_out}}:

{{DICT_TABLE}}

The cleaned file has more because of how the script counts stages. When it moves a stage into a row of its own year, the new row copies the source row's other cells, violations included. And HCD's export writes a blank historic-sites answer as `0` for 2018–2024 only, so the {{hist_2025}} rows the script moves into 2025 that carry that `0` break the 2025 rule.

{{X_dictlink}}

## 7. Where the export's errors came from {#history}

The name of the CSV format stands for "comma-separated values" which is self-explanatory. The standard CSV convention for preserving commas within a field (in other words, avoiding the separation that would otherwise occur) is to enclose the entry in double quotes, like this: `"1234 Main St, City, CA"`. The commas remain within the address field.

Without those double quotes, each comma moves the following characters to a new column, resulting in `1234 Main St | City | CA`. A double quote inside a quoted CSV field is represented by two consecutive double quotes.

Other formats use different escaping rules. JavaScript Object Notation (JSON) encloses strings in double quotes, so it uses `\"` to represent a quote inside the string. MySQL string literals can also use backslash escapes, unless `NO_BACKSLASH_ESCAPES` is enabled. A backslash does not replace the opening quote in either case.

In the public APR export I started with (52 columns, 2018–2024), backslashes and double quotes occurred in inconsistent sequences, including `\"` and longer runs of both characters. These sequences suggest repeated and/or inconsistent escaping. Before that file would parse, my script had to rewrite 135 corrupted opening quotes, 89 closing quotes and 72 line endings; 89 records were cut short, and 80 reporting years sat in the demolition-count field (Hesperia 33, Campbell 32, Colfax 9 and Ceres 6), which is how I first noticed.

<figure class="workbook-example"><img src="assets/hesperia2023-AN27.png" width="605" height="145" loading="lazy" alt="Nine cells from Hesperia’s original 2023 APR workbook. The middle cell, AN27, reads Used HCD Affordability Calculator to determine affordability level and ends with a stray double quote."><figcaption>Hesperia2023.xlsm, Table A2, AM26:AO28. Cell AN27 ends with a stray double quote.</figcaption></figure>

<p class="source">Quoting references: <a href="https://www.rfc-editor.org/rfc/rfc4180.html#section-2">CSV conventions (RFC 4180)</a> · <a href="https://www.rfc-editor.org/rfc/rfc8259.html#section-7">JSON strings (RFC 8259)</a> · <a href="https://dev.mysql.com/doc/refman/8.0/en/string-literals.html">MySQL string literals</a>.</p>

To repair the cut-short records, I requested the original submissions for the affected jurisdictions from HCD's APR team, who sent nine `.xlsm` workbooks. Comparing them with the export showed where the export lost data: 58 workbook rows had no record in the public CSV at all, 44 of them in Campbell's 2024 report. The workbook repair led to recommendations I made to HCD, which it implemented in the 2025 data round.

The current export, which adds 2025, the acutely-low and extremely-low income tier columns, `HISTORIC_SITES` and four geocoder columns, parses as written. None of the quote repairs, rebuilt records or workbook lookups is needed, no reporting year sits in the demolition field, and all 58 workbook rows are present. So the script no longer repairs anything: it checks the file's structure and stops if a future export breaks it again.

### A duplicate rule in HCD's form

Reading the workbooks HCD sent, I also found a duplicate rule in HCD's form. In the forms from 2021 onward (seven of the nine), the number of other density-bonus incentives column carries two limits on the same cells: 0 to 20, and then 0 to 100. Excel applies the first one, 0 to 20. I confirmed this by checking in Excel itself to see which rule is active on those cells in Campbell's 2024 form. This is harmless for people typing into the form, but a program that reads both rules can pick the wrong one. In the current export, one row has a value of 21, which Excel's rule would reject. That row is Larkspur, 2024.

Naturally, the popular Large Language Models Opus 5 and GLM 5.3 were tremendously helpful in unpacking the structure of the Excel workbooks and writing code around that structure. Because GLM 5.3 did most of the heavy lifting and is the lower-effort model of the two, I am optimistic that this sort of data troubleshooting will not be especially compute-intensive in the future.

## 8. Recommendations {#recommendations}

### Recommendation 1: Standardize validation when reports are completed and submitted

Practically speaking, no state agency can fully guarantee that self-reported data from local jurisdictions is entirely accurate without directly monitoring local reporting operations. HCD acknowledges this limitation on its [APR dataset page](https://data.ca.gov/@california-department-of-housing-and-community-development/housing-element-annual-progress-report-apr-data-by-jurisdiction-and-year), stating that the agency "does not independently verify information reported by local jurisdictions in their APR form."

Data validation can prevent entries that fail a field's requirements from entering the data pipeline. Those requirements include the type of value, its range and its relationship to other fields. A ZIP code entered as a price and a year entered as a demolition count are both numeric, but neither belongs in that field. Validation reduces data-cleaning overhead and makes later accuracy checks more practical.

Client-side validation checks data at the point of user input. Server-side validation checks submissions when HCD receives them. The first helps local staff correct entries while completing a report; the second applies the same requirements to the submitted file, including files whose local checks have been changed or bypassed.

One example where this could help is the non-deed-restricted, or NDR, category for housing affordable to moderate-income households or below. HCD instructs jurisdictions reporting these homes to explain how affordability was determined in Field 18, "Housing without Financial Assistance or Deed Restrictions." Its February 2026 APR webinar gives this example:

<figure class="recommendation-example"><img src="assets/apr-field18-example.png" width="440" height="872" loading="lazy" alt="HCD Field 18 example: affordability determined using the HCD Affordability Calculator and a permitting survey, describing a 700-square-foot studio with approximately $1,001–$1,500 monthly rent."><figcaption>California HCD, <a href="https://ies-apa.org/wp-content/uploads/Feb-2026-LNL-APRs-3.pdf#page=16">HCD APR Webinar, February 2026, slide 16</a>.</figcaption></figure>

The example puts square footage, a range of dollar amounts and the method used to establish affordability in the same cell. The webinar identifies four sources for Field 18:

<ol class="recommendation-list"><li>Listed rent or sales price.</li><li>Estimated rent or sales price reported by the developer.</li><li>Estimated rent or sales price based on listed prices of comparable homes.</li><li>A regional study of affordability by housing type published within the past two years, such as an ADU study.</li></ol>

If none of these sources exists, HCD directs jurisdictions to report the homes as above moderate income.

Checking whether a free-text entry supplies this information requires reading individual project descriptions. For future APR reports, separate numeric fields could collect the price or the lower and upper bounds of a price range, with a selection for monthly rent or sales price. Floor area could have its own field. A drop-down menu could identify the affordability method, accompanied by a source citation and date. HCD could then check whether the required information is present and consistently formatted across jurisdictions.

Standardized entries would also make comparisons with publicly available price data more practical. For example, unusually high or low rent estimates could be flagged for follow-up against comparable homes in the same jurisdiction, accounting for housing type, size and year. Flagged estimates would need review against the cited evidence.

Validation depends on the field: calendar dates, whole numbers of homes, percentages, street addresses and prescribed categories each need different checks. HCD's Excel forms already include validation and protection controls, but these controls need to be applied consistently across fields and submissions.

If a category of data is worth tracking, it is worth further standardizing the reporting format for it.

### Recommendation 2: Use server-side validation to process APR submissions

Validation should continue through the agency's internal processing and publication of statewide data. The inconsistent escape-character sequences described in [section 7](#history) disrupted column parsing even when a submission was valid in its original spreadsheet.

The public CSV alone cannot establish whether an error originated in a local submission or arose while HCD imported, combined or exported the data; it took Hesperia's original workbook to show that one began as a stray quote typed into a cell, which the conversion to CSV did not escape ([section 7](#history)). Cells containing formulas or fixed labels can be protected from edits, and usually are, but [client-side checks can be bypassed](https://developer.mozilla.org/en-US/docs/Learn_web_development/Extensions/Forms/Form_validation). HCD should therefore repeat the validation checks [server-side](https://formspree.io/blog/server-side-validation/) when it receives submissions.

### Recommendation 3: Use formal verification to support data validation

The dictionary check in section 6 works because HCD's data dictionary already states rules a computer can read. The next step is to use them everywhere. I recommend four strategies:

<ol class="recommendation-list"><li>Write each field's rules once, in a published machine-readable schema format such as <a href="https://specs.frictionlessdata.io/table-schema/">Frictionless Table Schema</a>, and use that one specification for the Excel form, HCD's intake checks and the public export.</li><li>Check that specification automatically for conflicts, like the duplicate 0–20 / 0–100 rule.</li><li>Publish the code translation between form values and export values.</li><li>Check each release against the specification before publishing it, including that every value lands in its intended column.</li></ol>

The form's own rule for demolitions only requires a whole number of zero or more, so a year like 2018 passes it. Catching values like that needs rules about how fields relate to each other (for example, demolished units compared with units in the project), which a formal specification can state and a computer can check.

For rules that are pure logic or arithmetic, HCD could also adopt proof tools, which can guarantee a check is correct for every possible input.

<p id="thanks">A huge thank-you to Farzad Mashhood and the entire APR team at apr@hcd.ca.gov for their advice and for providing the original submissions used in this analysis.</p>
