"""Collect new candidate papers for the preference graph to score.

Feeds (all from OpenAlex, limited to a publication-date window):
  cites_mine    papers citing one of the owner's papers (Tier A)
  cites_refs    papers citing a reference that at least MIN_REF_CITES of the owner's papers cite
  followed      papers by the followed authors
  top_authors   papers by seed authors with weight >= AUTHOR_MIN_WEIGHT
  top_topics    papers whose primary topic is one of the TOP_TOPICS highest-weighted topics

Usage:
  python scripts/collect.py --plan       start a run: fix the window (from the end of the last
                                         successful run) and print the searches to run by hand
  python scripts/collect.py              collect for the planned window
  python scripts/collect.py --days 7     manual override: the last 7 days

This is a dry run by design: it reads the database, never writes to it. The
deduplicated candidates are saved to cache/collect_candidates.json for the
scoring step. Papers already in the graph or in `seen` are dropped.
"""
import argparse
import json
import os
import sqlite3
import sys
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

import seed
from seed import (CACHE_DIR, DB_PATH, LAB_HEAD, LAB_MEMBERS, SELF_AUTHOR, SKIP_TYPES, WORK_FIELDS,
                  api_get, slim)

import versions

OWN_LAB = {SELF_AUTHOR, LAB_HEAD, *LAB_MEMBERS}
# Supplementary-material records are separate OpenAlex works but not papers.
COLLECT_SKIP_TYPES = SKIP_TYPES | {"supplementary-materials"}
# The two feeds built from the user's liked papers are switched on by
# "collect": {"liked_feeds": true} in score_config.json, or for one run by --liked-feeds.
SCORE_CONFIG_PATH = Path(__file__).resolve().parent.parent / "score_config.json"

# The window of a run starts from the end of the last successful run (written by
# record.py), so a missed or failed week is covered by the next run.
LAST_SUCCESS_PATH = DB_PATH.parent / "runs" / "last_success.json"
# Start this many days before the last run ended. OpenAlex adds about 10% of papers
# more than 3 days after their publication date, but under 1% more than 14 days
# after (measured 2026-12-11 on two feeds). Filtering by OpenAlex's own indexing
# date would be exact, but needs a paid OpenAlex plan.
OVERLAP_DAYS = 14
FIRST_RUN_DAYS = 10      # window when there is no successful run on record
MAX_WINDOW_DAYS = 60     # never look back further than this in one run


def read_json(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


MIN_REF_CITES = 2        # a reference counts if this many of the owner's papers cite it
AUTHOR_MIN_WEIGHT = 2.0
TOP_TOPICS = 8
ID_BATCH = 50

# Searches run by hand through the arxiv and pubmed MCP servers for the same
# window; this script does not call arXiv or PubMed itself. Their results are
# read from cache files and looked up in OpenAlex:
#   collect_arxiv_search.json   {"papers": [{"id", "title", "categories", "published", "queries"}]}
#   collect_pubmed_search.json  {"pmids": [...]}
ARXIV_QUERIES = {
    "Q1": 'abs:proteomics OR abs:Alzheimer OR abs:neurodegenerative OR abs:"protein biomarkers"',
    "Q2": "(cat:q-bio.QM OR cat:q-bio.BM OR cat:q-bio.GN) AND (cat:cs.LG OR cat:cs.AI)",
    "Q3": 'abs:"foundation model" AND (abs:protein OR abs:omics OR abs:biomedical OR abs:clinical)',
}
PUBMED_QUERIES = {
    "P1": "(Alzheimer*[tiab] OR neurodegenerat*[tiab] OR dementia[tiab]) AND "
          "(proteomic*[tiab] OR proteome[tiab])",
}


SEARCH_TITLE_MIN = 0.80  # below this, a copied arXiv title and OpenAlex's title disagree


def check_search_results(arxiv_hits, ax_works, pmid_hits, pm_works):
    """Find hand-copied search results that need confirming (WEEKLY.md step 3).

    arxiv_not_in_openalex  IDs OpenAlex does not know yet: these enter the run with
                           only the copied title, so a mistyped or invented ID would
                           go unnoticed
    arxiv_title_mismatch   IDs OpenAlex knows under a different title: usually a
                           mistyped ID that points at another real paper
    pmids_not_in_openalex  PMIDs OpenAlex does not know; these are simply left out
    """
    from difflib import SequenceMatcher
    oa = {w["arxiv"]: w for w in ax_works if not w["id"].startswith("arxiv:")}
    not_in, mismatch = [], []
    for i, p in arxiv_hits.items():
        w = oa.get(i)
        if w is None:
            not_in.append({"arxiv": i, "copied_title": p["title"]})
            continue
        a, b = versions.normalize(p["title"]), versions.normalize(w["title"])
        ratio = SequenceMatcher(None, a, b).ratio()
        if ratio < SEARCH_TITLE_MIN:
            mismatch.append({"arxiv": i, "copied_title": p["title"], "openalex_title": w["title"],
                             "similarity": round(ratio, 2)})
    found_pm = {w["pmid"] for w in pm_works}
    return {"arxiv_not_in_openalex": not_in, "arxiv_title_mismatch": mismatch,
            "pmids_not_in_openalex": [p for p in pmid_hits if p not in found_pm]}


def read_graph():
    conn = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)
    q = lambda sql, *a: conn.execute(sql, a).fetchall()
    g = {
        "tier_a": [r[0] for r in q("SELECT external_id FROM nodes WHERE source = 'tier_A'")],
        "refs": [r[0] for r in q(
            "SELECT n.external_id FROM edges e JOIN nodes n ON n.id = e.dst "
            "WHERE e.relation = 'cites' GROUP BY n.id HAVING COUNT(*) >= ?", MIN_REF_CITES)],
        "followed": [r[0] for r in q(
            "SELECT external_id FROM nodes WHERE type = 'author' AND source = 'follow'")],
        "top_authors": [r[0] for r in q(
            "SELECT external_id FROM nodes WHERE type = 'author' AND source = 'seed' "
            "AND weight >= ? ORDER BY weight DESC", AUTHOR_MIN_WEIGHT)],
        "top_topics": q("SELECT external_id, label, weight FROM nodes WHERE type = 'topic' "
                        "ORDER BY weight DESC, label LIMIT ?", TOP_TOPICS),
        "known_works": {r[0] for r in q("SELECT external_id FROM nodes WHERE type = 'paper'")}
                       | {r[0] for r in q("SELECT paper_id FROM seen")},
        "known_alt": {(r[0], r[1]) for r in q(
            "SELECT scheme, value FROM node_ids WHERE scheme IN ('doi', 'pmid', 'arxiv')")},
        "liked": sorted({r[0] for r in q("SELECT paper_id FROM events WHERE action = 'like'")
                         if r[0].startswith("W")}),
    }
    conn.close()
    # first and last authors of the liked papers, from the snapshots feedback.py saved
    snapshots = read_json(DB_PATH.parent / "feedback_papers.json", {})
    skip = OWN_LAB | set(g["followed"])
    authors = set()
    for pid in g["liked"]:
        a = (snapshots.get(pid) or {}).get("authors") or []
        if a:
            authors |= {a[0][0]} | ({a[-1][0]} if len(a) < 100 else set())
    g["liked_authors"] = sorted(authors - skip)
    return g


def fetch_feed(filters, window=None):
    """Return (total matching, every matching paper) across the filter batches."""
    total, works = 0, {}
    for flt in filters:
        cursor = "*"
        first = True
        while cursor:
            d = api_get("/works", filter=f"{flt},{window}" if window else flt,
                        sort="publication_date:desc",
                        select=WORK_FIELDS, cursor=cursor, **{"per-page": 200})
            if first:
                total += d["meta"]["count"]
                first = False
            for w in d["results"]:
                works[seed.short(w["id"])] = w
            cursor = d["meta"].get("next_cursor") if d["results"] else None
    return total, [slim(w) for w in works.values()]


def add_abstracts(candidates):
    """Attach abstracts to the candidates that have an arXiv ID (the methods list).

    OpenAlex stores an abstract as word -> positions. Papers OpenAlex has no
    abstract for are filled from collect_arxiv_abstracts.json ({arxiv_id: text}),
    which is populated by hand through the arxiv MCP.
    """
    # every candidate gets an abstract where OpenAlex has one: concept matching reads it
    wanted = [c for c in candidates if not c.get("abstract")]
    ids = [c["id"] for c in wanted if c["id"].startswith("W")]
    text = {}
    for w in seed.by_ids("/works", ids, "id,abstract_inverted_index"):
        index = w.get("abstract_inverted_index") or {}
        words = sorted((pos, word) for word, positions in index.items() for pos in positions)
        text[seed.short(w["id"])] = " ".join(word for _, word in words)
    from_arxiv = read_cache("collect_arxiv_abstracts.json", {})
    for c in wanted:
        c["abstract"] = text.get(c["id"]) or from_arxiv.get(c["arxiv"]) or ""
    have = [c for c in candidates if c["arxiv"]]
    missing = sorted(c["arxiv"] for c in have if not c.get("abstract"))
    print(f"abstracts: {len(have) - len(missing)} of {len(have)} arXiv candidates have one")
    (CACHE_DIR / "collect_arxiv_abstracts_missing.json").write_text(json.dumps(missing),
                                                                    encoding="utf-8")
    return missing


def read_cache(name, default):
    path = CACHE_DIR / name
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def batches(prefix, ids):
    ids = sorted(ids)
    return [f"{prefix}:{'|'.join(ids[i:i + ID_BATCH])}" for i in range(0, len(ids), ID_BATCH)]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--plan", action="store_true",
                    help="start a run: fix its window from the last successful run and print "
                         "the arXiv and PubMed searches to run by hand")
    ap.add_argument("--days", type=int,
                    help="manual override: use a window of the last N days instead of the planned one")
    ap.add_argument("--liked-feeds", action="store_true",
                    help="also collect papers citing liked papers and by their first/last authors")
    ap.add_argument("--abstracts-only", action="store_true",
                    help="only add missing abstracts to the saved candidate list")
    args = ap.parse_args()
    seed.API_KEY = os.environ.get("OPENALEX_API_KEY") or sys.exit("OPENALEX_API_KEY is not set")
    sys.stdout.reconfigure(encoding="utf-8")
    if args.abstracts_only:
        path = CACHE_DIR / "collect_candidates.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        add_abstracts(data["candidates"])
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return

    plan_path = CACHE_DIR / "run_window.json"
    if args.plan or args.days:
        today = date.today()
        if args.days:
            start, basis = today - timedelta(days=args.days), f"manual: last {args.days} days"
        else:
            last = read_json(LAST_SUCCESS_PATH, None)
            if last:
                start = date.fromisoformat(last["end"]) - timedelta(days=OVERLAP_DAYS)
                basis = (f"last successful run ended {last['end']}; "
                         f"starting {OVERLAP_DAYS} days earlier to catch late-indexed papers")
            else:
                start, basis = today - timedelta(days=FIRST_RUN_DAYS), \
                    f"no successful run on record: last {FIRST_RUN_DAYS} days"
            if (today - start).days > MAX_WINDOW_DAYS:
                start = today - timedelta(days=MAX_WINDOW_DAYS)
                basis += f"; capped at {MAX_WINDOW_DAYS} days"
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        plan_path.write_text(json.dumps({"start": str(start), "end": str(today), "basis": basis}),
                             encoding="utf-8")
    else:
        plan = read_json(plan_path, None) or sys.exit(
            "no planned window: run 'python scripts/collect.py --plan' first (or pass --days N)")
        start, today, basis = (date.fromisoformat(plan["start"]), date.fromisoformat(plan["end"]),
                               plan["basis"])
    window = f"from_publication_date:{start},to_publication_date:{today}"
    if args.plan:
        print(f"window: {start} to {today} ({(today - start).days} days; {basis})\n")
        print("arXiv searches (arxiv MCP, date_from/date_to as above, one call at a time):")
        for name, q in ARXIV_QUERIES.items():
            print(f"  {name}: {q}")
        print(f"save to {CACHE_DIR / 'collect_arxiv_search.json'} as")
        print('  {"window": ["%s", "%s"], "papers": [{"id": "2611.41881", "title": "...", '
              '"categories": ["stat.ME"], "published": "YYYY-MM-DD", "queries": ["Q1"]}]}' % (start, today))
        print("\nPubMed searches (pubmed MCP, entry date in the window above, PMIDs only):")
        for name, q in PUBMED_QUERIES.items():
            print(f"  {name}: {q}")
        print(f"save to {CACHE_DIR / 'collect_pubmed_search.json'} as")
        print('  {"window": ["%s", "%s"], "pmids": ["43052654", "..."]}' % (start, today))
        return
    g = read_graph()
    feeds = {
        "cites_mine": batches("cites", g["tier_a"]),
        "cites_refs": batches("cites", g["refs"]),
        "followed": batches("author.id", g["followed"]),
        "top_authors": batches("author.id", g["top_authors"]),
        "top_topics": batches("primary_topic.id", [t[0] for t in g["top_topics"]]),
    }
    liked_on = args.liked_feeds or read_json(SCORE_CONFIG_PATH, {}).get("collect", {}).get("liked_feeds")
    if liked_on:
        feeds["cites_liked"] = batches("cites", g["liked"])
        feeds["liked_authors"] = batches("author.id", g["liked_authors"])
        print(f"liked-paper feeds on: {len(g['liked'])} liked papers, "
              f"{len(g['liked_authors'])} of their first/last authors")
    print(f"window: {start} to {today} ({(today - start).days} days; {basis})")
    print(f"sources: {len(g['tier_a'])} of your papers, {len(g['refs'])} shared references, "
          f"{len(g['followed'])} followed authors, {len(g['top_authors'])} top authors, "
          f"{len(g['top_topics'])} top topics")
    for ext, label, weight in g["top_topics"]:
        print(f"   topic {weight:.3f}  {label}")

    def search_cache(name):
        """MCP search results, used only if they were collected for this window."""
        data = read_cache(name, {})
        if data and data.get("window") != [str(start), str(today)]:
            print(f"ignoring {name}: it is for window {data.get('window')}, not this one")
            return {}
        return data

    arxiv_hits = {p["id"]: p for p in search_cache("collect_arxiv_search.json").get("papers", [])}
    pmid_hits = search_cache("collect_pubmed_search.json").get("pmids", [])
    arxiv_cats = read_cache("arxiv_cache.json", {})
    arxiv_cats.update({i: p["categories"] for i, p in arxiv_hits.items()})

    fetched = {name: fetch_feed(filters, window) if filters else (0, [])
               for name, filters in feeds.items()}
    # MCP search results: take OpenAlex's record where it has one
    _, ax_works = fetch_feed(batches("doi", [f"10.48550/arxiv.{i}" for i in arxiv_hits]))
    found = {w["arxiv"] for w in ax_works}
    for i, p in arxiv_hits.items():
        if i not in found:  # not in OpenAlex yet: keep what arXiv gave us
            ax_works.append({"id": f"arxiv:{i}", "title": p["title"], "type": "preprint",
                             "date": p["published"], "doi": f"10.48550/arxiv.{i}", "pmid": None,
                             "arxiv": i, "refs": [], "topics": [], "keywords": [], "mesh": [],
                             "authors": [], "journal": None})
    fetched["arxiv_search"] = (len(arxiv_hits), ax_works)
    _, pm_works = fetch_feed(batches("pmid", pmid_hits))
    fetched["pubmed_search"] = (len(pmid_hits), pm_works)
    print(f"arXiv search: {len(arxiv_hits)} papers, {len(found & set(arxiv_hits))} already in OpenAlex; "
          f"PubMed search: {len(pmid_hits)} papers, {len(pm_works)} found in OpenAlex")
    check = check_search_results(arxiv_hits, ax_works, pmid_hits, pm_works)
    (CACHE_DIR / "collect_search_check.json").write_text(
        json.dumps(dict(check, window=[str(start), str(today)]), ensure_ascii=False, indent=1),
        encoding="utf-8")
    to_check = len(check["arxiv_not_in_openalex"]) + len(check["arxiv_title_mismatch"])
    print(f"search results to confirm through the arxiv MCP: {to_check} "
          f"({len(check['arxiv_not_in_openalex'])} not in OpenAlex, "
          f"{len(check['arxiv_title_mismatch'])} with a different title in OpenAlex); "
          f"PMIDs not in OpenAlex: {len(check['pmids_not_in_openalex'])}  "
          f"-> cache/collect_search_check.json")

    candidates, rows = {}, []
    for name, (total, works) in fetched.items():
        kept = 0
        for w in works:
            if w["type"] in COLLECT_SKIP_TYPES or w["id"] in g["known_works"]:
                continue
            if any((s, w[s]) in g["known_alt"] for s in ("doi", "pmid", "arxiv") if w[s]):
                continue
            kept += 1
            c = candidates.setdefault(w["id"], dict(w, feeds=[]))
            c["feeds"].append(name)
            c["arxiv_categories"] = arxiv_cats.get(w["arxiv"], []) if w["arxiv"] else []
        rows.append((name, total, len(works), kept))

    # Other versions of the same paper (confirmed by the user 2026-12-11): drop
    # candidates that are a version of a known paper (seed, already shown, liked),
    # and merge duplicate records within this batch.
    conn = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)
    known = versions.load_known(conn)
    conn.close()
    same, dupes = versions.find_versions(list(candidates.values()), known)
    removed = []
    for c, kid, ratio, shared in same:
        candidates.pop(c["id"], None)
        removed.append({"id": c["id"], "title": c["title"], "reason": f"version of known paper {kid} "
                        f"({known[kid]['why']})", "title_ratio": round(ratio, 2)})
    for keep, drop, ratio, shared in dupes:
        kept_c = candidates.get(keep["id"])
        if kept_c is not None and drop["id"] in candidates:
            kept_c["feeds"] = sorted(set(kept_c["feeds"]) | set(candidates.pop(drop["id"])["feeds"]))
            removed.append({"id": drop["id"], "title": drop["title"],
                            "reason": f"duplicate record of {keep['id']}", "title_ratio": round(ratio, 2)})
    print(f"versions of known papers removed: {len(same)}; duplicate records merged: {len(dupes)}")
    for r in removed:
        print(f"   - {r['title'][:100]}  ({r['reason']})")

    print(f"\n{'feed':14} {'matching':>9} {'fetched':>8} {'new':>6} {'only here':>10}")
    for name, total, n_fetched, kept in rows:
        only = sum(1 for c in candidates.values() if c["feeds"] == [name])
        print(f"{name:14} {total:>9,} {n_fetched:>8,} {kept:>6,} {only:>10,}")
    print(f"\nunique new candidates: {len(candidates):,}")
    by_n = Counter(len(c["feeds"]) for c in candidates.values())
    print("found by N feeds: " + ", ".join(f"{n} feed(s): {by_n[n]:,}" for n in sorted(by_n)))
    with_arxiv = sum(1 for c in candidates.values() if c["arxiv"])
    with_pmid = sum(1 for c in candidates.values() if c["pmid"])
    print(f"with an arXiv ID: {with_arxiv:,}   with a PMID: {with_pmid:,}")
    print("types: " + ", ".join(f"{t} {n}" for t, n in
                                Counter(c["type"] for c in candidates.values()).most_common(6)))
    dates = sorted(c["date"] for c in candidates.values() if c["date"])
    if dates:
        print(f"publication dates: {dates[0]} to {dates[-1]}")

    multi = sorted((c for c in candidates.values() if len(c["feeds"]) >= 2),
                   key=lambda c: (-len(c["feeds"]), c["date"] or ""), reverse=False)
    print("\ncandidates found by the most feeds (up to 15):")
    for c in multi[:15]:
        where = (c["journal"] or [None, "arXiv" if c["arxiv"] else "no journal"])[1]
        print(f"  {c['date']}  [{', '.join(c['feeds'])}]  {c['title'][:110]}  ({where})")

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    add_abstracts(list(candidates.values()))
    out = CACHE_DIR / "collect_candidates.json"
    out.write_text(json.dumps({"window": [str(start), str(today)],
                               "candidates": list(candidates.values())}, ensure_ascii=False),
                   encoding="utf-8")
    (CACHE_DIR / "collect_versions_removed.json").write_text(
        json.dumps({"window": [str(start), str(today)], "removed": removed}, ensure_ascii=False, indent=1),
        encoding="utf-8")
    print(f"\nsaved {len(candidates):,} candidates to {out}")
    print("Dry run: the database was read, not written.")


if __name__ == "__main__":
    main()
