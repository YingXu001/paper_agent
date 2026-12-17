# paper_agent

A personal paper-recommendation pipeline. It builds a preference graph from one
researcher's own papers, the papers they cite and the authors they follow, then
uses that graph each week to find new papers, rank them, screen the abstracts
and write summaries of the ones worth reading.

The scripts do the collecting, scoring and bookkeeping. The steps that need
judgment or a literature tool (searching arXiv and PubMed, screening abstracts,
reading full text, writing summaries) are done by Claude Code following the
runbook in [WEEKLY.md](WEEKLY.md).

> This repository is set up for one person. The owner's OpenAlex author ID, the
> followed authors and the data folder are constants in the scripts. To reuse it
> you would edit those; see [Adapting it](#adapting-it).

## How it works

```
seed papers ──► preference graph (SQLite)
                     │
new papers ──► collect ──► score ──► screen abstracts ──► read + summarise ──► record
 OpenAlex,                 two lists     keep / skip        full text where        seen, events
 arXiv, PubMed                                              openly available
                     ▲                                                              │
                     └────────────── your like / dismiss reactions ◄────────────────┘
```

1. **Seed.** Three tiers of papers go into the graph: the owner's papers
   (coefficient 1.0), the papers those cite (0.6), and papers by followed
   authors since 2023 (0.35). Each paper contributes topics, keywords, MeSH
   terms, authors, journals and arXiv categories as weighted nodes.
2. **Collect.** New papers come from OpenAlex (papers citing the owner's papers
   or shared references, new work by followed and high-weight authors, and the
   owner's top topics) plus arXiv and PubMed searches.
3. **Score.** Candidates are ranked into two lists: a *field* list scored
   against the graph, and a *methods* list of arXiv papers scored against a set
   of method concepts.
4. **Screen, read, summarise.** Abstracts are judged keep or skip; kept papers
   are read in full where open full text exists and summarised to a template.
5. **Record and learn.** Shortlisted papers go into `seen` so they are not
   shown again. Your `like` and `dismiss` reactions adjust term weights on the
   next run.

## Requirements

- Python 3 (standard library only; no packages to install)
- An OpenAlex API key in the environment variable `OPENALEX_API_KEY`
- [Claude Code](https://claude.com/claude-code) with the `pubmed` and `arxiv`
  MCP servers connected, for the search, screening and summary steps
- Windows paths are assumed: the database and caches live in
  `C:\Users\fiona\paper_agent_data\`, outside this repository

Metadata comes only from the OpenAlex API, the pubmed MCP and the arxiv MCP.
Authors are identified by OpenAlex ID or ORCID, never by name. The full project
rules are in [CLAUDE.md](CLAUDE.md).

## Setup (once)

```
python scripts/seed_authors.py                    # the owner and followed authors
python scripts/seed.py                            # dry run: fetch and print, no database writes
python scripts/seed.py --write --rule optimized   # write the seed graph
python scripts/load_concepts.py                   # load method concepts from concepts.txt
```

`seed.py` reads two optional cache files that are filled by hand through the
MCP servers (MeSH terms missing from OpenAlex, and arXiv categories); its dry
run lists what is missing. All scripts are re-runnable and do not create
duplicate nodes.

The seed graph does not update itself. Rebuild it about every three months, or
after a new paper of the owner's appears; the steps are in
[WEEKLY.md](WEEKLY.md), under "Rebuilding the seed graph".

## A weekly run

The full procedure, with its limits and the summary template, is in
[WEEKLY.md](WEEKLY.md). In outline:

```
python scripts/backup_db.py
python scripts/collect.py --plan      # fix the window, print the arXiv/PubMed searches
#   ... run those searches through the MCP servers and save the results ...
python scripts/collect.py
python scripts/score.py --field-quota 5 --methods-quota 7
python scripts/shortlist.py           # abstracts to screen
python scripts/verdicts.py set <n> keep|skip "<reason>"
python scripts/shortlist.py --kept    # papers to read in full
#   ... read and write output\summaries\<start>_to_<end>.md (in the data folder) ...
python scripts/record.py
```

The window of a run starts 14 days before the end of the last successful
run, so a missed week is covered by the next one.

### Reacting to a batch

```
python scripts/feedback.py like 1 3
python scripts/feedback.py dismiss 2
python scripts/feedback.py show
python scripts/feedback.py --dry-run like 1     # preview the effect
```

Papers are given by their number in the latest summaries file, or by DOI,
OpenAlex ID, arXiv ID or PMID.

## Monthly frontier report

Once a month, Claude Code proposes 3–5 emerging research areas relevant to the
owner's work, each with publication-count evidence, representative papers and
concrete research questions. The rules are in [FRONTIERS.md](FRONTIERS.md).

```
python scripts/trends.py      # growth of keywords and topics; read-only on the database
#   ... group qualifying terms into areas, find papers, write
#       output\frontiers\<YYYY-MM>_frontiers.md (in the data folder) ...
```

`trends.py` builds a pool of about 200 OpenAlex keywords and topics (from liked
papers, recent candidates and the seed graph) and compares counts over two
half-years and the last four years. Growth is shown relative to the median term
and to the owner's field topics, because OpenAlex tagging changes between years
distort raw counts. A run uses about 700 of the 10,000 daily OpenAlex credits;
counts are cached per day. It can only see directions that already have an
OpenAlex keyword or topic.

The scheduled task `monthly-frontier-report` runs it on the first Tuesday of
each month and compares the new report with the previous one (new, continuing,
cooling areas).

## Scripts

| Script | What it does | Writes to the database |
|---|---|---|
| `seed_authors.py` | Adds the owner and followed authors, resolved by ORCID | yes |
| `seed.py` | Builds the seed graph from the three tiers | with `--write` |
| `load_concepts.py` | Loads method concepts from `concepts.txt` as graph nodes | yes |
| `backup_db.py` | Dated copy of the database; keeps the 14 newest | no (writes a backup file) |
| `collect.py` | Gathers and deduplicates new candidate papers | no |
| `score.py` | Ranks candidates into the field and methods lists | no |
| `shortlist.py` | Prints shortlisted papers with abstracts | no |
| `verdicts.py` | Saves keep/skip verdicts for the shortlist | no |
| `record.py` | Stores shortlisted papers and verdicts; marks the run successful | yes (`seen`, `events`) |
| `feedback.py` | Records `like` / `dismiss` / `read` reactions | yes (`events`) |
| `trends.py` | Growth of keywords and topics for the monthly frontier report | no |

## Scoring

**Seed weights.** A term's weight is its tier coefficient × lift × a confidence
factor, where lift = log(the term's share among seed papers ÷ its share across
OpenAlex), clipped to [−1, 3], and confidence = n / (n + 2) for n occurrences
in the tier. Followed authors have a fixed weight of 3. Demographic MeSH tags
(Humans, Male, Aged, ...) are left out.

**Field score.**

```
score = content + 0.5 × author + citation + 0.5 × arXiv
```

`content` averages the paper's topic, keyword and MeSH weights; `author` is the
highest weight among its authors; `citation` gives 1 point per paper of the
owner's it cites (up to 2) and 0.1 per seed reference (up to 1); `arXiv` is the
mean weight of its arXiv categories.

**Method score** (arXiv papers only).

```
method = concepts + 0.5 × arXiv + 0.5 × author + reference part of citation
```

`concepts` sums, over concept groups, the highest weight among a group's terms
found in the title or abstract. Terms match as whole words or phrases; a
trailing `*` makes a stem (`proteom*`).

**Feedback.** Each liked paper adds 0.10, and each dismissed paper subtracts
0.05, on every term of that paper (first and last author only). A term on more
than 20% of candidates is skipped as generic, and a term's total adjustment is
capped at ±1.0. The adjustment is computed at scoring time from the `events`
table; stored weights are never changed by feedback.

Papers by the owner's own lab and papers already in `seen` are left out of both
lists.

## Configuration

| File | Purpose |
|---|---|
| [concepts.txt](concepts.txt) | Method concepts: `group \| weight \| term`. Load with `load_concepts.py` |
| [feedback_config.json](feedback_config.json) | Numbers for the feedback rule |
| [WEEKLY.md](WEEKLY.md) | Runbook, settings and limits for a weekly run |
| [CLAUDE.md](CLAUDE.md) | Project rules for Claude Code |
| [schema.sql](schema.sql) | Database schema: `nodes`, `edges`, `node_ids`, `events`, `seen` |
| `.claude/settings.json` | Tool permissions for unattended runs |

## Data outside the repository

Everything generated lives in `C:\Users\fiona\paper_agent_data\`:

| Path | Contents |
|---|---|
| `graph.db` | The preference graph and the `seen` / `events` tables |
| `backups\` | Dated database copies |
| `cache\` | Downloaded OpenAlex data, search results, shortlists, verdicts |
| `runs\` | One report per weekly run, and `last_success.json` |
| `output\summaries\` | The weekly paper summaries (kept out of the repository from 2026-12-17) |
| `output\frontiers\` | Monthly reports on emerging research areas |
| `feedback_papers.json` | Terms of papers you have reacted to |

Database files are never created inside the repository.

## Known limits

- **Full text.** Only openly available full text is read (PubMed Central,
  Europe PMC, arXiv). Paywalled papers are summarised from the abstract and
  marked as such.
- **Summaries are machine-written** and limited to what the text read states.
  They flag inconsistencies found in the papers, but they are not checked line
  by line against the source.
- **MeSH baseline is an estimate.** OpenAlex cannot count works per MeSH term,
  so shares come from a random sample of 10,000 PubMed-indexed works.
- **arXiv categories are incomplete.** Categories are known only for papers
  found by the arXiv searches or already in the seed; other arXiv candidates
  score zero on that part.
- **Method concepts are hand-written.** The broad terms `protein` and
  `proteins` pull in protein-design papers that are not about proteomics.
- **Abstract matches count in full.** A single mention of a concept in an
  abstract earns the same points as a paper that is about it.
- **OpenAlex author records can be wrong.** Two profiles carrying another
  person's ORCID are excluded by hand in `seed.py`.

## Adapting it

To use this for a different researcher, change:

- `DB_PATH` / `DATA_DIR` at the top of the scripts;
- `SEED_AUTHORS` in `seed_authors.py`;
- `SELF_AUTHOR`, `FOLLOWED_AUTHORS`, `SELF_EXTRA`, `LAB_MEMBERS`, `LAB_HEAD`
  and `EXCLUDED_AUTHORS` in `seed.py`;
- `ARXIV_QUERIES` and `PUBMED_QUERIES` in `collect.py`;
- `concepts.txt`, and the screening criteria in `WEEKLY.md`.
