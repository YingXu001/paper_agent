# Weekly paper run

A runbook for one complete pass of the pipeline: collect new papers, rank them
against the preference graph, screen abstracts, summarise the keepers, record
what was shown. Follow the steps in order. Read `CLAUDE.md` first; its rules
apply to everything here.

## Settings

| Setting | Value |
|---|---|
| Window | from 14 days before the end of the last successful run, up to today (set by `collect.py --plan`) |
| Field list | top 5 (`--field-quota 5`) |
| Methods list | top 7 (`--methods-quota 7`) |
| Database | `C:\Users\fiona\paper_agent_data\graph.db` |
| Cache | `C:\Users\fiona\paper_agent_data\cache\` |
| Summaries | `C:\Users\fiona\paper_agent_data\output\summaries\<start>_to_<end>.md` (outside the repository, so it is never pushed) |
| Run reports | `C:\Users\fiona\paper_agent_data\runs\<date>.md` |

### When it runs

The scheduled task `weekly-paper-run` fires on Monday and Tuesday at 08:00 and
12:00. The first slot of the week does the run; the later slots are retries.
Each slot first reads `runs/last_success.json`: if a run has already succeeded
since the most recent Monday 00:00 (local time), it stops at once and writes
nothing. A slot that fails (for example an MCP server not connecting) leaves
the file unchanged, so the next slot tries again. A separate read-only task,
`paper-feedback-reminder`, runs on Sunday at 20:00 to remind the user to report
papers they have read.

The monthly frontier report is not part of this run. The task
`monthly-frontier-report` fires every Tuesday at 14:00, after this run's slots,
and writes `output\frontiers\<YYYY-MM>_frontiers.md` once a month; on later
Tuesdays it finds that month's report and stops. Its procedure is in
[FRONTIERS.md](FRONTIERS.md).

### Rebuilding the seed graph (not part of the weekly run)

The seed graph (the owner's papers, their references, and the followed authors'
papers since 2023) was built once and does not update itself. Rebuild it about
every three months, and soon after the owner publishes a new paper. The Sunday
reminder says when the last rebuild (`runs/last_seed.json`) is over 90 days old.
A weekly run must never do this.

`seed.py` is on the deny list for Claude, so the user runs the commands that use
it; Claude fills the gaps and checks the result.

1. `python scripts/backup_db.py`
2. User: `python scripts/seed.py --refresh` (dry run; re-downloads from OpenAlex
   and lists the papers still missing MeSH terms or arXiv categories).
3. Claude: fill those gaps through the pubmed and arxiv MCP servers into
   `cache/mesh_cache.json` and `cache/arxiv_cache.json`, as listed in
   `cache/mesh_missing_pmids.json` and `cache/arxiv_missing_ids.json`.
4. User: `python scripts/seed.py` again (dry run, uses the cache) to confirm
   nothing is missing and to look at the top lists it prints.
5. User: `python scripts/seed.py --write --rule optimized`
6. Claude: check node counts, that the owner and followed authors kept their
   weights (0 and 3), that excluded authors are absent, and that
   `runs/last_seed.json` was written.

The weighting rule does not change; only the data does. Concepts, feedback and
`seen` are not touched. Nodes from the old seed that are no longer in the new
one stay in the graph with their old weights. If a new paper of the owner's is
filed in OpenAlex under someone else's profile, add its DOI to `SELF_EXTRA` in
`seed.py` first (author identities are confirmed by the user, per CLAUDE.md).

### How the window is set

`collect.py --plan` reads `runs/last_success.json`, which `record.py` writes at
the end of a run in which every shortlisted paper got a verdict. The window
starts 14 days before that run's end date and ends today. The overlap is there
because OpenAlex adds about 10% of papers more than 3 days after their
publication date, but under 1% more than 14 days after; papers already shown
are skipped through `seen`, so the overlap causes no repeats. A run that failed or was skipped leaves the file unchanged, so the
next run covers the gap. With no successful run on record the window is the
last 10 days, and it never reaches back more than 60 days. The planned window
is saved to `cache/run_window.json` and every later step of the run uses it.

## Limits for an unattended run

A weekly run may read the database, write to `seen` and `events` through
`record.py`, write cache files, write one new summaries file, and write its
run report to `C:\Users\fiona\paper_agent_data\runs\<date>.md`, plus the run
records that `record.py` and `metrics.py --csv` keep in the same folder
(`last_success.json`, `batches\`, `metrics.csv`). It must not:

- change any weight, `concepts.txt`, `feedback_config.json`, or any script;
- record `like`, `dismiss` or `read` reactions (only the user reacts);
- run `seed.py --write`, `seed_authors.py` or `load_concepts.py`;
- commit, push, or delete anything;
- use Google Scholar, a browser, or any source other than the OpenAlex API,
  the pubmed MCP and the arxiv MCP;
- match authors by name.

If a step fails or a tool is unavailable, stop at that step, then write the
run report (step 9) saying what happened and what was completed. Do not work
around it with another source.

## Steps

### 0. Check the tools

`OPENALEX_API_KEY` must be set, and the `pubmed` and `arxiv` MCP servers must
be connected. If either MCP is missing, stop and report.

### 1. Back up

    python scripts/backup_db.py

### 2. Run the arXiv and PubMed searches

    python scripts/collect.py --plan

This fixes the window for the run and prints it, with the searches and the two
files to save. Then:

- **arXiv** (arxiv MCP `search_papers`): run each query with the printed
  `date_from` / `date_to`, `sort_by="date"`, `abstract_mode="none"`,
  `max_results=50`, paging until `has_more` is false or 150 results. One call
  at a time; arXiv needs 3 seconds between requests.
- **PubMed** (pubmed MCP `pubmed_search_articles`): run each query with
  `dateRange` set to the window and `dateType="edat"`, `maxResults=300`,
  PMIDs only.

Save both result files in exactly the printed format, including the `window`
line (the collector ignores a file whose window does not match). Copy IDs,
titles and categories from the tool output; never fill anything in from memory.

### 3. Collect

    python scripts/collect.py

It uses the window planned in step 2 and takes a few minutes. It also drops
candidates that are another version of a paper already known (seed, already
shown, or liked; for example the published version of a preprint), merges
duplicate records within the batch, and lists what it removed (see
`scripts/versions.py`; the list is saved to `cache/collect_versions_removed.json`).
Give the number removed in the report.

**Confirm the copied search results.** `collect.py` compares the arXiv results
you saved in step 2 with OpenAlex and lists the ones that need confirming in
`cache/collect_search_check.json`:

- `arxiv_not_in_openalex`: IDs OpenAlex does not know yet;
- `arxiv_title_mismatch`: IDs OpenAlex knows under a different title, usually a
  mistyped ID that points at another paper.

For each listed ID, call arxiv MCP `get_abstract` (one call at a time). If the ID
does not exist, or arXiv's title is not the title you copied, the copy is wrong:
remove that entry from `cache/collect_arxiv_search.json` (if an arXiv title
search finds the intended paper, add it back with the correct ID and title).
If anything was changed, run `python scripts/collect.py` again. Give the number
confirmed and the number corrected in the report. PMIDs that OpenAlex does not
know are simply left out and need no action. It prints how many candidates each feed gave and how many
arXiv candidates have an abstract. If some are missing, their arXiv IDs are in
`cache/collect_arxiv_abstracts_missing.json`: fetch those abstracts with the
arxiv MCP, add them to `cache/collect_arxiv_abstracts.json` (`{arxiv_id: text}`,
keeping what is already there), then run

    python scripts/collect.py --abstracts-only

### 4. Score

    python scripts/score.py --field-quota 5 --methods-quota 7

This applies the user's recorded reactions automatically and leaves out papers
already in `seen` and papers from the user's own lab.

### 5. Screen the abstracts

    python scripts/shortlist.py

If `shortlist.py` prints "NO ABSTRACT AVAILABLE" for a paper:

1. if it has a PMID, read the abstract with pubmed MCP `pubmed_fetch_articles`;
2. if it has an arXiv ID, read it with arxiv MCP `get_abstract`;
3. otherwise skip it with the reason "no abstract available".

Never judge a paper as a keep from its title alone.

Read every abstract and give each paper a verdict:

    python scripts/verdicts.py set <number> keep "<one-line reason>"
    python scripts/verdicts.py set <number> skip "<one-line reason>"

- **Field list — keep** if it builds on multiplex fluid proteomics in
  neurodegeneration the way the user's papers do: new cohorts, panels,
  platforms, classifiers or signatures in plasma or CSF. **Skip** single-analyte
  assay validation, pure mechanism or cell biology, tissue-only omics, and
  broad narrative reviews.
- **Methods list** (journal papers and preprints as well as arXiv) — **keep**
  if it is a foundational AI method, model, agent system or benchmark the user
  could use in biomedical research: models or benchmarks for wide protein or
  omics tables (hundreds to thousands of proteins, hundreds to tens of
  thousands of people), biomedical foundation models, and AI agents or
  co-scientists for scientific and clinical discovery. The user has marked
  papers of all three kinds as useful. **Skip** pathology imaging, protein
  sequence or structure design, applications outside biomedicine, and papers
  that only mention these ideas in passing.

Judge each paper against these criteria on its own. Do not keep a paper because
the batch is thin or because nothing else fits: keeping nothing is a valid
result for a week. A borderline paper is a skip unless you can name the specific
thing in it the user would use.

Finish with `python scripts/verdicts.py list`; every paper must have a verdict.
The list also shows each kept paper's summary number.

### 6. Read the kept papers

    python scripts/shortlist.py --kept

For each kept paper try, in order:

1. pubmed MCP `pubmed_fetch_fulltext` with the PMCID or PMID;
2. pubmed MCP `pubmed_europepmc_search` (by DOI or title) and
   `pubmed_europepmc_fetch`;
3. for arXiv papers, arxiv MCP `download_paper` then `read_paper` (or the
   outline and section tools), one call at a time.

If none gives full text, summarise from the abstract and say so. Do not try
other routes.

"Read in full" means the main text: introduction, methods, results, discussion
and limitations. Appendices and supplementary material may be left out; say so
in the **Read:** line (for example "full text, main text only"). If you could
read only part of the main text, mark the paper "partial text" and say which
sections you read.

### 7. Write the summaries

Write `C:\Users\fiona\paper_agent_data\output\summaries\<start>_to_<end>.md`, using the window dates printed by
`collect.py`. Start with a short header (date generated, counts of candidates,
shortlisted and kept, how many were read in full) and an index table
(`# | List | Paper | Read`). Then one section per kept paper, field list first,
in the summary-number order from `verdicts.py list`:

    ### <title>
    *<venue>, <date>. DOI <doi>.* **Read:** full text (<source id>) OR abstract only.

    **What they did.** 2-3 sentences: design, cohorts and sizes, platform, analysis.

    **Main results.** 3-5 bullets with the key numbers.

    **What is new or worth borrowing.** 1-3 bullets.

    **Relation to your work.** 1-3 sentences addressed to the user as "you".
    (For methods papers use **Could you use it on proteomic data?** instead.)

    **Caveats.** 1-3 bullets, including any inconsistency found inside the paper.

About 200-280 words per paper, shorter if abstract-only. Rules:

- Every statement must come from the text actually read. Never add results,
  sample sizes or methods from memory.
- Say a paper cites or replicates the user's work only if the text read shows it.
- The reader is an expert in fluid proteomics for neurodegenerative disease
  (NULISA, Olink, SomaScan panels; machine-learning classifiers; the GNPC
  consortium). Do not explain basics of that field; do explain ML method
  details briefly.

### 8. Record

    python scripts/record.py

Run it after the summaries file exists, so kept papers are recorded as
`summarised`. It is safe to run twice. When every shortlisted paper has a
verdict it prints "run marked successful"; that is what moves the next
window forward.

### 9. Report

Write the report to `C:\Users\fiona\paper_agent_data\runs\<today's date>.md`
on every run, including a run that stopped early (if a report for today
already exists, add a new section to it instead of replacing it). Then give
the same report as the final message. It contains:

- window, candidates collected, shortlisted, kept, read in full;
- the kept papers with their summary numbers and one-line reasons;
- the path of the summaries file;
- whether `record.py` marked the run successful;
- the table printed by `python scripts/metrics.py --csv` (run it after
  `record.py`), which shows for each batch how many papers were collected,
  shortlisted, kept, and later liked or dismissed by the user;
- anything that failed or was skipped, and for a run that stopped early, at
  which step and why;
- a reminder that the user can react with
  `python scripts/feedback.py like <numbers>` / `dismiss <numbers>`, where the
  numbers are the summary numbers from this run's summaries file (not the
  shortlist numbers). They refer to this batch only until the next run; older
  papers are given by DOI or OpenAlex ID.
