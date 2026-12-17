# Monthly research-frontier report

Once a month, propose 3–5 emerging research areas relevant to the user's work,
each backed by publication counts and real papers, with concrete research questions.
This file holds the rules. Change them here; the monthly task follows this file.

## Output

- File: `C:\Users\fiona\paper_agent_data\output\frontiers\<YYYY-MM>_frontiers.md`
  (outside the repository, never pushed).
- Language: English, matching the weekly summaries.
- Nothing is written to the database. The report is read-only work.

## 1. Trend data

Run `python scripts/trends.py`. It writes `cache/trends_<date>.json` in the data folder
and uses about 700 of the 10,000 daily OpenAlex credits (counts are memoised per day).
If it fails with HTTP 429, wait and re-run; do not raise `WORKERS`.

Fields used from each term:
- `field_growth`: half-year growth (last 182 days vs the 182 before) within the user's
  field topics, relative to the field baseline. The most reliable signal.
- `year_growth`: current year so far vs last full year, relative to the median term.
- `years`: counts for the last four years. `since`: first year with 10 or more works
  (unreliable for old words that changed meaning; judge from `years` instead).

## 2. Selecting areas

A term qualifies if either holds:
- `field_growth` >= 1.5, or
- `year_growth` >= 2.0 and the current-year count >= 50.

Then:
- Group related qualifying terms into one area, so one direction does not take
  several places. Terms from the same theme that just miss the thresholds may be
  listed as supporting evidence, marked "below threshold".
- Keep 3–5 areas. Rank by in-field growth first, then year growth.
- Qualifying terms not used in an area go in "Also qualifying, not developed",
  with one line on why (too broad, likely a tagging artefact, off-topic).

## 3. Representative papers

2–4 per area, real and verified, each with DOI (or PMID / arXiv ID):
- First, papers from the weekly summaries in `output\summaries\` and liked papers
  (`feedback_papers.json` in the data folder: title, DOI, abstract, keywords). Mark them "(in your summaries, <date>)" or "(liked)".
- Then search OpenAlex, the pubmed MCP or the arxiv MCP (3 s between arXiv requests).
  Prefer 2025–2026 papers in or near the user's field: reviews or benchmark papers
  that define the area, and papers that apply it to fluid biomarkers, proteomics,
  neuroimaging or Alzheimer's disease.
- Never list a paper that was not retrieved in this run or found in the summaries.

## 4. Report structure

```
# Research frontiers, <Month YYYY>
Generated <date>. Trend windows: A <dates> vs B <dates>; years <y-3>–<y>.
Compared with: <previous report file, or "first issue">.

## Overview
| # | Area | In-field growth | Year growth | Status vs last month |
Status: new / continuing / cooling.

## <n>. <Area name>
**What it is.**                1–2 sentences.
**Evidence.**                  Table: term | in field (half-year) | year vs year | series.
**Representative papers.**     2–4 papers, with IDs.
**Why it matters to you.**     Link to the user's data and methods.
**Possible research questions.** 2–3 concrete questions, each naming the data
                               it would use and the first step.
**Uncertainties.**             Data limits. Label speculation "[speculation]".

## Also qualifying, not developed
## Cooling or dropped since last month
## Method notes
```

## 5. Comparing with last month

Read the newest earlier report in `output\frontiers\` and its `cache/trends_<date>.json`.
- new: area not in last month's overview.
- continuing: in both.
- cooling: in last month's overview but no term qualifies now. List these in
  "Cooling or dropped since last month" with the old and new numbers.

## 6. Writing rules

- Numbers come from the trends file; do not round growth beyond one decimal.
- Every claim about a paper must come from its abstract or full text, not its title.
- Say plainly what the counts cannot show: OpenAlex tagging changes between years,
  and areas without an established keyword or topic are invisible to `trends.py`.
