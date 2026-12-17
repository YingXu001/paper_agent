"""Find research directions that are growing, as raw material for the monthly frontier report.

For a pool of OpenAlex keywords and topics around the owner's interests, counts
the works published in the last half-year (A) and the half-year before (B), and
works per calendar year, and reports three views: accelerating now (A vs B),
risen over the last year (this year vs last), and new (first reached 10 works a
year in the last three years). Growth is relative to the median term of the pool. It then counts the same within
"your field": works that also carry one of the owner's main topics or the topics
of liked papers. Read-only on the database; the result is saved to
cache/trends_<date>.json for the report.

The pool:
  - keywords and topics of the papers the user liked;
  - keywords and topics found in at least MIN_CANDIDATE_HITS of the latest
    collected candidates (cache/collect_candidates.json);
  - the highest-weighted keywords and topics of the seed graph.

Usage:
  python scripts/trends.py
"""
import json
import os
import statistics
import sqlite3
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import seed
from score import term_regex
from seed import CACHE_DIR, DB_PATH, api_get

HALF = 182                  # days in each comparison window
CANDIDATE_KEYWORDS = 120    # most frequent keywords among the latest candidates added to the pool
CANDIDATE_TOPICS = 40
MIN_CANDIDATE_HITS = 10     # ...and only if they appear at least this often
GRAPH_KEYWORDS = 80         # highest-weighted seed keywords added to the pool
GRAPH_TOPICS = 25
# Growth is measured against works that already have a topic: OpenAlex has not
# finished indexing the latest half-year, and only topic-tagged works can carry
# the keywords and topics counted here (checked 2026-12-17).
BASELINE = "primary_topic.domain.id:1|2|3|4"
FIELD_TOPICS = 15           # owner's main topics that define "your field" (plus liked papers' topics)
MIN_RECENT = 50             # a term needs this many works in the last half-year to be ranked
FIELD_CHECK = 100           # how many of the fastest-growing terms get the in-field count
SMOOTH = 20                 # added to both counts so small terms do not look explosive
WORKERS = 1                 # one request at a time: 2 or 4 in parallel hit OpenAlex's burst
                            # limit (2026-12-17). A run costs about 700 of the key's 10,000
                            # daily credits; counts are kept for the day so a re-run is cheap.
_MEMO = {}
_MEMO_PATH = CACHE_DIR / f"trends_counts_{date.today()}.json"


def count(flt):
    if not _MEMO and _MEMO_PATH.exists():
        _MEMO.update(json.loads(_MEMO_PATH.read_text(encoding="utf-8")))
    if flt not in _MEMO:
        _MEMO[flt] = api_get("/works", filter=flt, select="id", **{"per-page": 1})["meta"]["count"]
        if len(_MEMO) % 50 == 0:
            _MEMO_PATH.write_text(json.dumps(_MEMO), encoding="utf-8")
    return _MEMO[flt]


def years(flt):
    """{year: works} for a filter, from OpenAlex's group-by on publication year."""
    key = "years:" + flt
    if not _MEMO and _MEMO_PATH.exists():
        _MEMO.update(json.loads(_MEMO_PATH.read_text(encoding="utf-8")))
    if key not in _MEMO:
        d = api_get("/works", filter=flt, group_by="publication_year")
        _MEMO[key] = {g["key"]: g["count"] for g in d["group_by"] if g["key"].isdigit()}
    return {int(y): n for y, n in _MEMO[key].items()}


def main():
    seed.API_KEY = os.environ.get("OPENALEX_API_KEY") or sys.exit("OPENALEX_API_KEY is not set")
    sys.stdout.reconfigure(encoding="utf-8")
    today = date.today()
    a0, a1 = today - timedelta(days=HALF), today - timedelta(days=1)
    b0, b1 = a0 - timedelta(days=HALF), a0 - timedelta(days=1)
    win_a = f"from_publication_date:{a0},to_publication_date:{a1}"
    win_b = f"from_publication_date:{b0},to_publication_date:{b1}"

    conn = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)
    label = {}
    graph_kw = [(e, l) for e, l in conn.execute(
        "SELECT external_id, label FROM nodes WHERE type = 'keyword' ORDER BY weight DESC LIMIT ?",
        (GRAPH_KEYWORDS,))]
    graph_tp = [(e, l) for e, l in conn.execute(
        "SELECT external_id, label FROM nodes WHERE type = 'topic' ORDER BY weight DESC LIMIT ?",
        (GRAPH_TOPICS,))]
    field_topics = [e for e, _ in graph_tp[:FIELD_TOPICS]]
    liked_ids = [r[0] for r in conn.execute("SELECT paper_id FROM events WHERE action = 'like'")]
    concept_rx = [term_regex(t) for (t,) in conn.execute("SELECT label FROM nodes WHERE type = 'concept'")]
    conn.close()

    snapshots = json.loads((DB_PATH.parent / "feedback_papers.json").read_text(encoding="utf-8")) \
        if (DB_PATH.parent / "feedback_papers.json").exists() else {}
    liked = [snapshots[p] for p in liked_ids if p in snapshots]
    cands = json.loads((CACHE_DIR / "collect_candidates.json").read_text(encoding="utf-8"))
    kw_hits, tp_hits = Counter(), Counter()
    for c in cands["candidates"]:
        for k in c["keywords"]:
            kw_hits[k[0]] += 1
            label[("keyword", k[0])] = k[1]
        for t in c["topics"]:
            tp_hits[t[0]] += 1
            label[("topic", t[0])] = t[1]

    # A term from the liked papers joins only if two or more liked papers carry it, or it
    # matches one of the method concepts: a keyword found on a single liked paper is often
    # that paper's application ("multiple myeloma", "ABCA1"), not the user's interest.
    liked_hits = Counter()
    for p in liked:
        for k in p["keywords"]:
            liked_hits[("keyword", k[0])] += 1
            label[("keyword", k[0])] = k[1]
        for t in p["topics"]:
            liked_hits[("topic", t[0])] += 1
            label[("topic", t[0])] = t[1]
    pool = {}
    skipped_liked = []
    for key, n in liked_hits.items():
        if n >= 2 or any(rx.search(label[key]) for rx in concept_rx):
            pool[key] = f"liked papers ({n})"
            if key[0] == "topic" and key[1] not in field_topics:
                field_topics.append(key[1])
        else:
            skipped_liked.append(label[key])
    for k, n in kw_hits.most_common(CANDIDATE_KEYWORDS):
        if n >= MIN_CANDIDATE_HITS:
            pool.setdefault(("keyword", k), f"in {n} recent candidates")
    for t, n in tp_hits.most_common(CANDIDATE_TOPICS):
        if n >= MIN_CANDIDATE_HITS:
            pool.setdefault(("topic", t), f"in {n} recent candidates")
    for e, l in graph_kw:
        pool.setdefault(("keyword", e), "seed graph")
        label[("keyword", e)] = l
    for e, l in graph_tp:
        pool.setdefault(("topic", e), "seed graph")
        label[("topic", e)] = l

    def flt(key):
        kind, ext = key
        return f"keywords.id:{ext.split('/')[-1]}" if kind == "keyword" else f"topics.id:{ext}"

    field = "topics.id:" + "|".join(field_topics)
    print(f"windows: A {a0} to {a1}, B {b0} to {b1}")
    print(f"liked-paper terms left out (one paper only, no concept match): {len(skipped_liked)}, e.g. "
          + ", ".join(skipped_liked[:8]))
    print(f"pool: {len(pool)} terms ({sum(1 for k in pool if k[0] == 'keyword')} keywords, "
          f"{sum(1 for k in pool if k[0] == 'topic')} topics); your field = {len(field_topics)} topics",
          flush=True)
    base_a, base_b = count(f"{BASELINE},{win_a}"), count(f"{BASELINE},{win_b}")
    field_a, field_b = count(f"{field},{win_a}"), count(f"{field},{win_b}")
    base = base_a / base_b
    field_base = field_a / field_b
    print(f"OpenAlex works with a topic: A {base_a:,} vs B {base_b:,} (x{base:.2f}); "
          f"your field: A {field_a:,} vs B {field_b:,} (x{field_base:.2f})", flush=True)

    keys = sorted(pool)
    with ThreadPoolExecutor(WORKERS) as ex:
        a = list(ex.map(lambda k: count(f"{flt(k)},{win_a}"), keys))
        b = list(ex.map(lambda k: count(f"{flt(k)},{win_b}"), keys))
    # year over year: this calendar year so far against last year, and when the term took off
    cur = today.year
    base_years = years(BASELINE)
    base_y = base_years.get(cur, 0) / max(base_years.get(cur - 1, 1), 1)
    with ThreadPoolExecutor(WORKERS) as ex:
        ys = list(ex.map(lambda k: years(flt(k)), keys))
    print(f"year over year: topic-tagged works {base_years.get(cur - 1, 0):,} in {cur - 1}, "
          f"{base_years.get(cur, 0):,} in {cur} so far (x{base_y:.2f})", flush=True)
    rows = []
    for k, na, nb, y in zip(keys, a, b, ys):
        started = min((yr for yr, n in y.items() if n >= 10 and yr <= cur), default=None)
        rows.append({"kind": k[0], "id": k[1], "label": label.get(k, k[1]), "why": pool[k],
                     "recent": na, "before": nb,
                     "raw_growth": (na + SMOOTH) / (nb + SMOOTH),
                     "years": {str(yr): y.get(yr, 0) for yr in range(cur - 3, cur + 1)},
                     "raw_year_growth": (y.get(cur, 0) + SMOOTH) / (y.get(cur - 1, 0) + SMOOTH),
                     "since": started})
    # Growth is shown relative to the median term of the pool. OpenAlex changes how it
    # tags works from year to year (one topic: 62,364 -> 21,186 -> 22,650 -> 48,350 works
    # in 2023-2026), so comparing with other terms is fairer than comparing with all works.
    sized = [r for r in rows if r["recent"] >= MIN_RECENT]
    med = statistics.median(r["raw_growth"] for r in sized)
    med_y = statistics.median(r["raw_year_growth"] for r in sized)
    for r in rows:
        r["growth"] = round(r["raw_growth"] / med, 2)
        r["year_growth"] = round(r["raw_year_growth"] / med_y, 2)
    print(f"median term in the pool: half-year x{med:.2f}, {cur} vs {cur - 1} x{med_y:.2f} "
          f"(growth below is relative to these)", flush=True)
    ranked = sorted((r for r in rows if r["recent"] >= MIN_RECENT), key=lambda r: -r["growth"])
    by_year = sorted((r for r in rows if r["years"][str(cur)] >= 4 * MIN_RECENT),
                     key=lambda r: -r["year_growth"])
    newer = sorted((r for r in rows if r["since"] and r["since"] >= cur - 3
                    and r["years"][str(cur)] >= MIN_RECENT), key=lambda r: -r["years"][str(cur)])
    check = list({id(r): r for r in ranked[:FIELD_CHECK] + by_year[:50]}.values())
    with ThreadPoolExecutor(WORKERS) as ex:
        fa = list(ex.map(lambda r: count(f"{flt((r['kind'], r['id']))},{field},{win_a}"), check))
        fb = list(ex.map(lambda r: count(f"{flt((r['kind'], r['id']))},{field},{win_b}"), check))
    for r, na, nb in zip(check, fa, fb):
        r["field_recent"], r["field_before"] = na, nb
        r["field_growth"] = round((na + 5) / (nb + 5) / field_base, 2)

    def show(title, items, n):
        print(f"\n{title}")
        print(f"  {'growth':>6} {'recent':>8} {'before':>8}  {'in field':>15}  term  [kind; why in pool]")
        for r in items[:n]:
            inf = (f"{r['field_recent']:>6,} (x{r['field_growth']:.1f})" if "field_recent" in r else "")
            print(f"  x{r['growth']:<5.1f} {r['recent']:>8,} {r['before']:>8,}  {inf:>15}  "
                  f"{r['label']}  [{r['kind']}; {r['why']}]")

    def show_years(title, items, n):
        print(f"\n{title}")
        print(f"  {'yearly':>6} {'since':>5}  works per year ({cur - 3}..{cur})       term  [kind; why in pool]")
        for r in items[:n]:
            series = " -> ".join(f"{r['years'][str(yr)]:,}" for yr in range(cur - 3, cur + 1))
            print(f"  x{r['year_growth']:<5.1f} {r['since'] or '-':>5}  {series:30}  "
                  f"{r['label']}  [{r['kind']}; {r['why']}]")

    show("accelerating now: last half-year vs the one before (relative to the median term):",
         ranked, 25)
    show_years(f"risen over the last year: {cur} so far vs {cur - 1} (relative to the median term):",
               by_year, 25)
    show_years(f"new directions: first reached 10 works a year in {cur - 3} or later:", newer, 15)
    in_field = sorted((r for r in check if r.get("field_recent", 0) >= 10),
                      key=lambda r: -r["field_growth"])
    show("fastest-growing within your field (works that also carry one of your topics):", in_field, 25)
    _MEMO_PATH.write_text(json.dumps(_MEMO), encoding="utf-8")
    out = CACHE_DIR / f"trends_{today}.json"
    out.write_text(json.dumps({"windows": {"A": [str(a0), str(a1)], "B": [str(b0), str(b1)]},
                               "baseline": {"all": [base_a, base_b], "field": [field_a, field_b]},
                               "field_topics": field_topics, "terms": rows}, ensure_ascii=False),
                   encoding="utf-8")
    print(f"\nsaved {len(rows)} terms to {out}")


if __name__ == "__main__":
    main()
