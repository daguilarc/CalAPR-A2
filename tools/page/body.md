<div class="hero">

<h1>How to (mostly) clean California's housing data</h1>

<h2 id="background">Background</h2>

In 2017, Governor Jerry Brown signed [SB 35](https://leginfo.legislature.ca.gov/faces/billNavClient.xhtml?bill_id=201720180SB35) and [AB 879](https://leginfo.legislature.ca.gov/faces/billNavClient.xhtml?bill_id=201720180AB879), requiring local governments to collect and submit data on housing development approvals in Annual Progress Reports to the state's Department of Housing and Community Development. This data is remarkably granular, reporting a variety of features on a per-project basis. Prior to HCD's publication of the APR data, there was no publicly available repository of such data for the whole state. One would have had to slog through inconsistent databases maintained by local governments to get even half of this data.

The APR tables are a landmark achievement for the state's housing regulatory agency, but as I began to work with it, I began to hear anecdotally from other researchers that the data was unreliable, with some opting to use private data brokers instead. I soon learned why.

When I started comparing building permits and completions by jurisdiction, another researcher suggested that I calculate construction rates for each jurisdiction, net of demolitions, because new housing developments may include demolitions of existing residences, especially for single-family homes. This seemed simple enough, but once I tried, I found some jurisdictions inexplicably reporting large negative numbers. Upon closer inspection, some demolition counts on specific rows included numbers like "2018" or "2024," which is to say, calendar years obviously being sliced and diced into the wrong column. That finding sent me down the deep rabbit hole from which this project emerged.

To make a long story short, the reason for these initial data quality issues boiled down to specific ways that Microsoft Excel spreadsheets were converted to comma-separated values (the CSV format). The public Table A2 CSV contained quote and escape-character errors that disrupted parsing or put values in the wrong columns. HCD fixed much of this in its 2025 data publication, as I will discuss in [section 6](#history). Subsequently, I realized that many cities were submitting duplicates inconsistently, contrary to HCD's instructions, which made accurate deduplication an arduous (and likely incomplete) task.

While what follows is a fairly dry technical memo, we should always keep the human stakes for this work in mind. As of my writing this, California has the highest share of its homeless population living unsheltered of any state in the nation ([63.5% in January 2025](https://www.kff.org/other-health/state-indicator/estimates-of-people-experiencing-homelessness-by-sheltered-status/), from [HUD's 2025 Annual Homelessness Assessment Report](https://www.huduser.gov/portal/datasets/ahar/2025-ahar-part-1-pit-estimates-of-homelessness-in-the-us.html)). An estimated 181,934 Californians were homeless in January 2025 ([state fact sheet on HUD's 2025 count](https://endhomelessness.org/wp-content/uploads/2026/06/CA-2025-PIT-Data-Fact-Sheet.pdf)), about 46 of every 10,000 residents of a state of about 39.6 million ([Department of Finance, revised January 1, 2025 estimate, May 2026](https://dof.ca.gov/Forecasting/Demographics/estimates-e1/)).

The state's housing shortage has been a source of national embarrassment and international mockery for many years. For decades, its construction has been outpaced by its population growth. The Legislative Analyst's Office estimated that the state should have built 70,000 to 110,000 more homes than it did in each year from 1980 to 2010, and in the 2010s California added 3.2 times as many people as new residences ([PPIC](https://www.ppic.org/blog/new-housing-fails-to-make-up-for-decades-of-undersupply/)). In the six years to January 2025 it built 677,000 homes while gaining only 39,000 residents, yet vacancy rates did not rise ([PPIC](https://www.ppic.org/blog/has-adding-more-homes-than-people-eased-californias-housing-crisis/)). This lag is a direct hindrance on new household formation, by definition — i.e., a household is defined by living in a house.

New housing construction, particularly in urban cores that reduce transportation costs and greenhouse gas emissions ([Jones and Kammen, 2014](https://doi.org/10.1021/es4034364)), will make the difference for many households between living with or without a roof over their head, in or outside of California. This data is intended to track this activity in every city and county in the state, with a variety of features about each new residential project, to track each local government's progress toward state-mandated housing production goals ([HCD, Regional Housing Needs Allocation](https://www.hcd.ca.gov/rhna)).

A few thousand data entry errors in a spreadsheet of nearly a million rows may add up to a small rounding error, but for jurisdictions with relatively small top-line numbers, the effects can be significant. Under-counting, over-counting, or mis-classifying data points can have real impacts on real communities in California, informing consequential decisions over state grants and regulatory oversight. Fortunately, if readers will pardon the double-negative, I don't believe this problem is insurmountable.

APR rows typically report homes at three stages: entitlement approval, building permit issuance, and certificate of occupancy. The first means the project has every land-use approval it needs to apply for a building permit; the second is permission to build a specific building designed according to applicable building regulations; the third, a certificate of occupancy or another form of readiness such as a final inspection or notice of completion, can be considered a "completion": for most jurisdictions it is the last step before residents can move in ([HCD, APR instructions](https://www.hcd.ca.gov/sites/default/files/docs/planning-and-community/housing-element/2026-apr-instructions.pdf), pages 4, 5 and 17). A residential project moves through these stages in order, and one row can report the same project at more than one of them, such as its building permit and its completion. Therefore, new homes should be counted separately by stage, rather than summed across multiple stages on the same row.

**Dec. 10, 2026 Update:** Thanks to an inquiry from Warren Wells, I discovered that a few cities have no records in the latest Table A2 release, which may or may not mean they had no housing activity to report. (I'm pretty sure at least [some of them did](https://www.linkedin.com/posts/city-of-vernon_cityofvernonca-community-vernonproud-activity-7415120173491277824-op1J).) I have since notified HCD and greyed out those cities on the map. Thank you, Warren!

<p class="source"><a href="https://www.hcd.ca.gov/apr">Annual Progress Reports</a><br><a href="https://github.com/daguilarc/CalAPR-A2/blob/main/data-cleanup/tablea2_parsefilter_repair.py">Full Python cleaning script</a></p>

</div>

<div class="snapshot"><div class="stat"><strong>{{total}}</strong><span>rows in HCD's export</span></div><div class="stat"><strong>−{{gone}}</strong><span>rows removed: duplicates and rows with no stage left to count</span></div><div class="stat"><strong>+{{relocated}}</strong><span>rows split off to move a development stage to the calendar year of its recorded date</span></div><div class="stat"><strong>{{written}}</strong><span>rows in the cleaned file</span></div></div>
<p class="snapshot-note">Data: HCD's Table A2 export of {{export_date}}. Last run: {{run_date}} · This is a work in progress; I cannot guarantee accuracy of any output.</p>

## 1. Using this script to clean the data {#pipeline}

Run `python3 data-cleanup/tablea2_parsefilter_repair.py` from the GitHub repo. The script reads `tablea2.csv` and the reviewed decisions in `data-cleanup/reference/`, and writes the cleaned CSV, a list of possible typos and the edge decision matrix to the repository root.

The script checks the file's structure, checks the export against HCD's data dictionary, counts each stage in the year of its date, and removes duplicate rows. With `--verify-log`, every change it makes is listed in a verification log, with the row's position in the export.

{{FLOW_MAIN}}

{{X_main}}

### How the script reads the file

Before it reads anything, the script checks the file's structure: every record must have the header's 69 fields, and the text must be UTF-8 with no NUL byte and no [carriage return](https://en.wikipedia.org/wiki/Carriage_return) inside a field. The script reads the file with both Python's `csv` reader and pyarrow, and the two read a carriage return inside a field differently, so the script rejects it. If any record fails, the script stops and names its line rather than clean a damaged file. The header must also be the 69-column export these rules were written for in the expected order; otherwise the script stops and names the missing, extra or misplaced columns.

The script then reads every column as strings using the pyarrow library. Strings keep the data's literal values: if the script guessed each column's type instead, it would turn a literal `N/A` into a blank and `012` into 12. Only a blank cell and the export's `NULL` marker are missing; a literal `N/A`, `NA`, `None` or `null` stays as-written. The reporting year and each count column whose values are all whole numbers, with the same text before and after conversion, are converted to integers (40 columns in this export). A column that holds a literal token such as `N/A` stays text as a whole; the token is never turned into 0. A row whose reporting year is not a whole number is removed as an invalid reporting year. `DENSITY_BONUS_TOTAL` stays as text because some of its values are decimals.


## 2. Date and reporting-year checks {#dates}

I started out with a method advised by HCD's APR team and other researchers: match each row's stage dates to its reporting year, so that housing activity is counted in the year it occurred, and drop all rows in which these years fail to match. For various reasons, relying solely on this method leaves out a considerable portion of valid data, and leaves potential duplicates in place. When I first tried it, my code dropped a whole row when its first parseable date (permit, then entitlement, then completion) falls in another year, even when that stage happened and is reported nowhere else, and it cannot tell a stage reported again in a later year from a new one. [Section 5](#diagnostics) compares this basic approach to the full pipeline to see how many more valid rows can be subsequently recovered.

For each stage that reports new residences, the script compares its date with the row's reporting year. However, a stage dated outside the row's reporting year is not counted on that row if the same home's stage is counted from another row; otherwise it is counted on its own in the year of its date if that year is 2018–2025, or excluded if it falls outside of that range. A stage dated in its reporting year is counted there; when two reports each date the same home's stage in their own year with the same count, it is counted once. A stage with a missing date, or a date from which the script cannot extract a year, is counted in the reporting year unless another year's report dates the same home's stage with the same count.

To be clear, I think HCD's initial recommendation to filter by matching stage dates to the reporting year is sound. Cities and counties are not giving us useful information about permitting and construction of new housing if they count a project stuck for several years between entitlement and permitting as a new entitlement during each of those years.

Many jurisdictions' reports repeat permits and occupancy certificates from earlier years again. The pattern is general rather than a feature of any one city. Counting each residence for a particular stage only in the year that stage was initially recorded keeps the same permit from being double-counted in a later year's report. HCD's instructions allow activity from earlier years to be listed again, but tell jurisdictions to leave a stage's date blank when it falls outside the reporting year ([HCD, APR instructions](https://www.hcd.ca.gov/sites/default/files/docs/planning-and-community/housing-element/2026-apr-instructions.pdf), pages 14, 16 and 17), and a unit reported in a later year's APR does not count toward that year ([HCD, APR FAQ](https://www.hcd.ca.gov/sites/default/files/docs/planning-and-community/housing-element/2026-apr-faq.pdf), page 15).

It isn't immediately obvious why some years may not match in a given project submission, but it seems fair to not count a stage in a reporting year that its date does not support. I did review individual records: the nine original workbooks HCD sent ([section 6](#history)), the records behind the {{edge_cases}} edge cases, through permit records and listings online ([section 3](#deduplication)), and the {{interpreted}} stage dates later than the export itself (see Rule 2 below). Some of that settled which of a mismatched date and reporting year is wrong: each of those {{interpreted}} dates is read as the date the reviewed file gives, and I set the year in which each edge case's records' stages count. For the rest, the script trusts the stage date over the reporting year and counts each stage in the year of its own date (see Rule 9 below). Where a jurisdiction entered the wrong date, the script counts that stage in the wrong year, or not at all, and the export alone cannot show where. Reviewing even more individual submissions would show how often that happens.

{{FLOW_DATE}}

Before any other rule runs, if a row's reporting year is not a whole number from 2018 to 2025, the script removes the row; on this export it removed none. The script needs each row's reporting year: an undated stage counts in it, and two rows are compared as filings of the same year or of different years. As of my latest run on {{run_date}}, the script moves {{relocated}} stages ({{relocated_units}} homes) into rows of the year of their date. It leaves {{blanked}} stage cells ({{blanked_units}} homes) uncounted on their own row: {{owned}} because the same home's stage counts on another row, {{once}} because two reports date the same home's stage in their own years with the same count, {{out_window}} because the date falls outside 2018–2025, and {{blanked_other}} under narrower rules, each named in the verification log.

{{TRUTH}}

The script extracts each stage date's year with one function, which it applies once to each distinct date value. That function extracts a year from a leading `YYYY-MM-DD` date (at least ten characters, so `2020-03` gives no year) or a three-part slash string ending in a four-digit year. It does **not** validate the full calendar date. Numeric reporting `YEAR` must be one of 2018–2025.

## 3. Removing duplicate rows {#deduplication}

Deduplication was tricky to sort out because various jurisdictions provide duplicates or potential/likely-duplicates in a variety of ways, contradicting HCD's guidance in some way or another. There were too many edge-cases to fully systematize without heuristics, or educated guesses about the reasons for similarities between duplicate rows.

First, the script compares whole rows and removes a row that equals another in every column except latitude, longitude, standardized address and score ({{identical}} rows). If a row equals another in every column but one, those four columns aside, and the row's value in that one column is missing (blank or a token such as `N/A`), the script removes the row as a copy ({{blank_copies}} rows: {{blank_field}} with a missing field and {{blank_id}} with a missing tracking ID). It merges two rows describing the same home in the same reporting year that differ only in one stage date ({{one_date}} rows, plus {{d1t}} where the two dates differ by one character, a likely typo).

However, if rows are identical in every column, those four columns aside, but carry no permit number and no street address with a house number, the script keeps and counts all of them, because nothing shows they are one home: two identical rows could be two accessory dwelling units. The script pairs each such row only with the rows identical to it, and flags each for review ({{unlabeled}} rows). When several rows carry the same home's stage with the same count, the script counts it once.

Rows that differ in any compared column stay apart. Two accessory dwelling unit permits on one San Diego lot, PMT-3201619 and PMT-3201620, each for 2 homes issued 2023-11-20, stay two rows because their tracking IDs differ.

The script treats an Assessor's Parcel Number (APN) or tracking ID that reads N/A, NA, None or NULL, in any case or punctuation, as missing information rather than an identifier. That text stays in the cleaned file. The script removes a row with a missing ID only when every other compared column equals an identified row's.

A project that is genuinely entitled, permitted, and completed in the same year (a miracle, perhaps, but one can hope!) would be counted as such.

A row the script removes as a copy can differ from the row it keeps in the ignored columns, a blank column or a stage date; the kept row's values survive. With `--verify-log`, each removal is listed in the verification log.

{{X_dedup}}

The script then applies the following conditional rules:

1. if a row's reporting year is not a whole number from 2018 to 2025, removes the row.
2. if an edge case lists a stage date (a date later than the export itself), reads it as the date the case gives to decide the year the stage counts in, and keeps the date as entered.
3. compares every two records of one jurisdiction and county that share a permit number, a project-name id or an address block, and decides from their addresses, parcel numbers and permit numbers whether they are the same home.
4. reads the edge cases settled by hand from `edge_cases.json`; each, apart from the date readings of Rule 2, decides whether its records' stages count and in which year.
5. if a row is identical to another apart from the four geocoder columns, removes it, unless the rows have no permit number and no street address with a house number, in which case it keeps and flags each of them.
6. if a row equals another in every column but one, the four geocoder columns aside, and its value in that one column is missing, removes the row as a copy and logs the missing field in `possible_typos.csv`.
7. if two rows of one filing describe the same home and differ only in one stage date, merges them.
8. if a stage reports homes but has no readable date, counts it in the row's reporting year, unless another filing holds a dated copy of the same home's stage with the same count.
9. counts each stage that reports homes in the year of its own date, once per home, and if that year is outside 2018–2025, does not count it.
10. if a project row and the unit rows of the same project, in different filings, report the same stage on the same date, counts only the filing with the largest total.
11. if a row has no counted stage left, removes it, even when it carries a demolition count.
12. if an edge case gives a stage's running total, writes the count the case publishes in the stage's count column; the count as filed is in the decision matrix.
13. writes the cleaned CSV, with one more row for each stage counted in a year other than its filing year, and `possible_typos.csv` and `edge_decision_matrix.csv`.

After this, manually reviewed edge-cases yielded heuristics for guessing the most-likely reading, which I logged in a Decision Matrix [here](data/edge_decision_matrix.csv), and fed into the script in a JSON file. These principles settled them, and some decisions in `edge_decision_matrix.csv` cite them by number:

<!-- was S1-1, S1-2, S1-4, S1-6, S2-2, S2-3, S2-4, S2-5 -->
1. Evidence only: a case is settled by its own column values or by online research; no numeric cutoff decides a case (a definition, such as how many digits a unit label has, is not a cutoff).
2. Compare every column of the rows, not dates alone.
3. A demolition and its replacement are not duplicates.
4. Every case is settled; where the rows do not settle it, research comes before a reading of the rows.
5. Different legitimate permit numbers are two homes; the same number, or no number at the same address and parcel, is one home.
6. One address is one house, unless the permit numbers differ (a replacement, where both count); one completion per address, in the certificate-of-occupancy year where the rows show it, else the later year.
7. One permit number is one permit with one issue date; different unit labels are different units.
8. Every pair merged as one home is read once in every source column.


## 4. Output files {#outputs}

After running all of this, the script produces three files in the repository root:

- `tablea2_cleaned_parsefilter_repair.csv`: the cleaned data, {{written}} rows, with the same 69 columns as HCD's export.
- `possible_typos.csv`: {{typos}} values the script flags as possible entry errors, including conflicts between copies of a row, each logged as entered.
- [`edge_decision_matrix.csv`](data/edge_decision_matrix.csv): every decision settled by hand, the case's number repeating: a row for each record the script counts or leaves out under an edge case, a row for each stage date the script reads under a reviewed reading (Rule 2), a row for each tracking-id prefix that marks a planning case in a jurisdiction (Rule 3), which names no record, and a row for each of the two records of a copy removed after review, the one removed and the one kept. Each row gives the case's category, the line in the export CSV named in the column header (for example `Row # (Dec 5 Export)`) where the record starts, as a text editor numbers it (line 1 is the header), the count and year it publishes, the decision and its evidence, and the source URL where the case cites one. The script reads the cases from `data-cleanup/reference/edge_cases.json`, which holds all of a case's records in one entry and finds each record by its row's contents, so a reordered export still matches; the CSV gives each record its own row so it reads in a spreadsheet. The copy in `docs/data/` is the published one.

With `--verify-log`, the script also writes the per-change verification log.

### What this script can and cannot fix

I was reluctant to produce a script that inserted any information that was not already in the original Table A2 CSV, so some data is necessarily lost:

- **Entered values are not corrected.** The script does not correct a value a jurisdiction entered. Where it does not count a stage on a row, it blanks that stage's cells there; where I replaced a count after review, the decision matrix keeps the count as filed. It logs {{typos}} possible entry errors in `possible_typos.csv`. For {{interpreted}} stage dates later than the export itself, it reads the date under a reviewed reading (for example, the filing year) to decide the year the stage counts in, and keeps the date as entered; the stage is then decided like any other, so the script can still leave it uncounted on its row (another filing's copy counts, or the read year is outside 2018–2025).
- **Stages outside 2018–2025 are not counted.** {{out_window}} stage cells carry a date outside the reporting window and no copy inside it.
- **Implausible dates.** Five stage dates in the export are far in the future, and likely typos: building permits issued in 2109 and 2048, an entitlement in 2819, and two dates in 2035. The script reads each as an entry error and counts it under a reviewed reading: 2819 as 2019, 2109 as 2019, 2048 as 2018, and both 2035 dates as 2025.

## 5. Diagnostic statistics {#diagnostics}

As far as I can tell, this extra layer of complexity marginally improved data quality over the originally recommended method. The original date filter method involved checking the first parseable date in permit, entitlement and completion order against the reporting year, excluding rows with no parseable date. On this export it excludes {{orig_out}} of {{total}} rows ({{orig_out_pct}}). The script removes {{gone}} rows ({{gone_pct}}): {{no_stage}} with no stage left to count after the date rules and {{dups}} duplicates. Where a stage is dated in another year, it counts the stage in the year of its date instead of dropping its row ({{relocated}} stages moved into rows of their own year).

{{CHART}}

### Checking against HCD's data dictionary {#verification}

HCD publishes a [Table A2 data dictionary](https://data.ca.gov/dataset/housing-element-annual-progress-report-apr-data-by-jurisdiction-and-year) that lists each field's type and, for some fields, its allowed values. The script turns the parts of it that a computer can read unambiguously into checks for each reporting year: whole numbers, decimals and calendar dates where the dictionary declares them, the score's range, and the allowed values of seven categories.

The check accepts the forms that give the same answer as an allowed value:

- `Y` and `N` count as `Yes` and `No`, in any case, with trailing punctuation or an explanation such as `No, state mins`.
- A blank or a placeholder such as `N/A` counts as no answer, and so does the `0` that HCD's export writes for a blank answer in the infill, historic-sites (2018–2024) and demolished-unit tenure columns.
- A number written with a thousands separator, such as `1,000`, counts as that number.
- A category that differs from an allowed value only in case, spacing or punctuation, or leaves off its last words, such as `Development Standards`, counts as that value.
- In the demolished-or-destroyed column, `No` with no demolished units counts as no answer, `Yes` with demolished units counts as an answer, and `Demolition` counts as `Demolished`.
- The density bonus incentives column takes any description, because the dictionary's list of incentives ends in "Other."

This is close to what is often called "fuzzy matching," in which exact-text conditions are loosened to include values close enough to what was intended. Here it takes the form of normalization: the script lists the variants it accepts rather than scoring how similar two values are. Some of this will always be necessary when a submission form does not enforce the exact shape of what is entered.

On this export, no value conflicts with the dictionary.

{{X_dictlink}}

## 6. Why CSVs can have parsing errors in the first place {#history}

The name of the CSV format stands for "comma-separated values" which is self-explanatory. The standard CSV convention for preserving commas within a field (in other words, avoiding the separation that would otherwise occur) is to enclose the entry in double quotes, like this: `"1234 Main St, City, CA"`. The commas remain within the address field.

Without those double quotes, each comma moves the following characters to a new column, resulting in `1234 Main St | City | CA`. A double quote inside a quoted CSV field is represented by two consecutive double quotes.

Other formats use different escaping rules. JavaScript Object Notation (JSON) encloses strings in double quotes, so it uses `\"` to represent a quote inside the string. MySQL string literals can also use backslash escapes, unless `NO_BACKSLASH_ESCAPES` is enabled. A backslash does not replace the opening quote in either case.

In the public APR export I started with (52 columns, 2018–2024), backslashes and double quotes occurred in inconsistent sequences, including `\"` and longer runs of both characters. These sequences suggested repeated and/or inconsistent escaping. Before that file would parse, my script had to rewrite 135 corrupted opening quotes, 89 closing quotes and 72 line endings; 89 records were cut short, and 80 reporting years sat in the demolition-count field (Hesperia 33, Campbell 32, Colfax 9 and Ceres 6), which is how I first noticed.

<figure class="workbook-example"><img src="assets/hesperia2023-AN27.png" width="605" height="145" loading="lazy" alt="Nine cells from Hesperia’s original 2023 APR workbook. The middle cell, AN27, reads Used HCD Affordability Calculator to determine affordability level and ends with a stray double quote."><figcaption>Hesperia2023.xlsm, Table A2, AM26:AO28. Cell AN27 ends with a stray double quote.</figcaption></figure>

<p class="source">Quoting references: <a href="https://www.rfc-editor.org/rfc/rfc4180.html#section-2">CSV conventions (RFC 4180)</a> · <a href="https://www.rfc-editor.org/rfc/rfc8259.html#section-7">JSON strings (RFC 8259)</a> · <a href="https://dev.mysql.com/doc/refman/8.0/en/string-literals.html">MySQL string literals</a>.</p>

To repair the cut-short records, I requested the original submissions for the affected jurisdictions from HCD's APR team, who sent nine `.xlsm` workbooks. Comparing them with the export showed where the export lost data: 58 workbook rows had no record in the public CSV at all, 44 of them in Campbell's 2024 report. The workbook repair led to recommendations I made to HCD, which it implemented in the 2025 data round.

The current export, which adds 2025, the acutely-low and extremely-low income tier columns, `HISTORIC_SITES` and four geocoder columns, parses as written. No reporting year is moved to a demolition field, and all 58 workbook rows are present. The script no longer needed to be focused on fixing Excel-to-CSV parsing errors. Instead, it now focuses on clearing up duplicate counts from data entry errors. It also checks the file's structure and stops if a future export breaks it again.

One conversion error remains in the current export. {{apn_sci}} parcel numbers (APNs) appear in scientific notation, such as `1.134E+11` in Redding. Excel shows and saves a long number this way when a cell holds it as a number rather than as text, and it keeps only the first few digits, so the original parcel number cannot be recovered from the export. Chino's reports hold {{apn_chino}} of them and San Bernardino County's {{apn_sbc}}, all in reports for {{apn_first}} through {{apn_last}}. The export alone does not show whether the conversion happened in a jurisdiction's own spreadsheet or in HCD's processing of the submissions; the original workbooks would. The script leaves each value as entered and lists it in `possible_typos.csv`.

## 7. Recommendations {#recommendations}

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

Validation should continue through the agency's internal processing and publication of statewide data. The inconsistent escape-character sequences described in [section 6](#history) disrupted column parsing even when a submission was valid in its original spreadsheet.

It is a good idea to omit inaccurate information; it is better to prevent inaccuracies in the first place if the data is worth collecting. Server-side validation could flag discrepancies between stage dates and the reporting year for follow-up and correction before the data are published.

The public CSV alone cannot establish whether an error originated in a local submission or arose while HCD imported, combined or exported the data. Cells containing formulas or fixed labels can be protected from edits, and usually are, but [client-side checks can be bypassed](https://developer.mozilla.org/en-US/docs/Learn_web_development/Extensions/Forms/Form_validation). HCD should therefore repeat the validation checks [server-side](https://formspree.io/blog/server-side-validation/) when it receives submissions.

### Recommendation 3: Check the form, intake and export against one machine-readable specification

The dictionary check in section 5 works because HCD's data dictionary already states rules a computer can read. The next step is to use them everywhere. I recommend four strategies:

<ol class="recommendation-list"><li>Write each field's rules once, in a published machine-readable schema format such as <a href="https://specs.frictionlessdata.io/table-schema/">Frictionless Table Schema</a>, and use that one specification for the Excel form, HCD's intake checks and the public export.</li><li>Check that specification automatically for conflicts.</li><li>Publish the code translation between form values and export values.</li><li>Check each release against the specification before publishing it, including that every value lands in its intended column.</li></ol>

The form's own rule for demolitions only requires a whole number of zero or more, so a year like 2018 would still pass strict validation on that rule undetected. Catching errors like this would involve setting rules about how fields relate to each other (for example, demolished units compared with units in the project), which a formal specification can state for a computer to check.

True deduplication enforced in the submission pipeline would require more formal rules about legitimate edge cases. For example, my method rests on the (perhaps naive) assumption that the same building can only be permitted and built once. It does not contemplate a building permitted, redesigned, and then permitted again unless this is explicitly logged as a real edge case in the decision matrix. That's probably not the most failsafe way to enforce deduplication in the long term.

Naturally, the popular Large Language Models Opus 5 and GLM 5.3 were tremendously helpful in unpacking the structure of the Excel workbooks and writing code around that structure. Because GLM 5.3 did most of the heavy lifting and is the lower-effort model of the two, I am optimistic that this sort of data troubleshooting will not be especially compute-intensive in the future.

## Acknowledgements {#thanks}

A huge thank-you to Farzad Mashhood and the entire APR team at apr@hcd.ca.gov for their advice and for providing the original submissions used in this analysis. I am grateful to the California YIMBY Education Fund and Sobrato Philanthropies for their support of this research. I also wish to thank Darrell Owens and Quinn Underriner for their early coding advice.

