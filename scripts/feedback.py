"""Record the user's reactions to papers and show the weight adjustments they produce.

Usage:
  python scripts/feedback.py like 3 8 15          record reactions
  python scripts/feedback.py dismiss 6
  python scripts/feedback.py read 2
  python scripts/feedback.py remove 6             delete the user's reactions to a paper
  python scripts/feedback.py show                 print current reactions and adjustments
  python scripts/feedback.py --dry-run like 1 17  show the effect without recording anything

A paper can be given as its number in the current summaries file, an OpenAlex
ID (W...), a DOI, an arXiv ID or a PMID. A paper you read elsewhere, which is
not in the candidate list, can be given by OpenAlex ID or DOI; its details are
then fetched from OpenAlex.

Reactions go into the events table (action like / dismiss / read). A paper has
at most one of like or dismiss: recording one replaces the other. Re-running a
command adds nothing.

Rule (confirmed by the user on 2026-12-01; numbers in feedback_config.json):
  each liked paper adds `like`, each dismissed paper subtracts `dismiss`, on
  every term of the paper: its topics, keywords, MeSH terms, arXiv categories,
  matched concepts, and its first and last author only. A term found on more
  than `generic_term_share` of the scored candidates that carry that kind of
  term is skipped. A term's total adjustment is limited to +/- `max_adjustment`.
  The adjustment is computed here from the events table every time; node
  weights in the graph are never changed by feedback.

So that a reaction keeps its meaning after the candidate cache is replaced,
the paper's terms are saved to feedback_papers.json beside the database when
the reaction is recorded.
"""
import argparse
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

DATA_DIR = Path(r"C:\Users\fiona\paper_agent_data")
DB_PATH = DATA_DIR / "graph.db"
CACHE_DIR = DATA_DIR / "cache"
SNAPSHOT_PATH = DATA_DIR / "feedback_papers.json"
CONFIG_PATH = Path(__file__).resolve().parent.parent / "feedback_config.json"
WEIGHT_MIN, WEIGHT_MAX = -1.0, 3.0
KINDS = ("topic", "keyword", "mesh", "arxiv_category", "concept")


def load_config():
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def load_json(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def paper_terms(paper, concepts, author_positions):
    """Return {(kind, external_id): label} for the terms feedback applies to."""
    out = {}
    for t in paper["topics"]:
        out[("topic", t[0])] = t[1]
    for k in paper["keywords"]:
        out[("keyword", k[0])] = k[1]
    for m in paper["mesh"]:
        out[("mesh", m["ui"])] = m["name"]
    for x in paper.get("arxiv_categories", []):
        out[("arxiv_category", "arxiv:" + x)] = x
    text = paper["title"] + " " + (paper.get("abstract") or "")
    for _, term, _, rx in concepts:
        if rx.search(text):
            out[("concept", "concept:" + term)] = term
    authors = paper["authors"]
    if authors and len(authors) < 100:  # lists of 100 are cut off, so the last author is unknown
        picks = ([authors[0]] if "first" in author_positions else []) + \
                ([authors[-1]] if "last" in author_positions else [])
    else:
        picks = authors[:1] if "first" in author_positions else []
    for a in picks:
        out[("author", a[0])] = a[1]
    return out


def generic_terms(candidates, concepts, limit):
    """Terms on more than `limit` of the candidates that carry that kind of term."""
    count, having, label = Counter(), Counter(), {}
    for c in candidates:
        terms = paper_terms(c, concepts, [])
        if not c.get("abstract"):
            # concepts are matched in title and abstract, so their share is measured
            # only over candidates that have an abstract
            terms = {k: v for k, v in terms.items() if k[0] != "concept"}
        for kind in KINDS:
            if any(k[0] == kind for k in terms) or (kind == "concept" and c.get("abstract")):
                having[kind] += 1
        for key, name in terms.items():
            count[key] += 1
            label[key] = name
    return {key: (n / having[key[0]], label[key]) for key, n in count.items()
            if having[key[0]] and n / having[key[0]] > limit}


def reactions(conn, extra=None):
    """Latest like/dismiss per paper: {paper_id: 'like' | 'dismiss'}."""
    out = {}
    for paper_id, action in conn.execute(
            "SELECT paper_id, action FROM events WHERE action IN ('like', 'dismiss') ORDER BY ts, rowid"):
        out[paper_id] = action
    out.update(extra or {})
    return out


def adjustments(reacted, snapshots, concepts, generic, cfg):
    """Return {(kind, external_id): {'adj', 'label', 'likes', 'dismisses'}} under the rule."""
    out = {}
    for paper_id, action in reacted.items():
        paper = snapshots.get(paper_id)
        if paper is None:
            continue
        for key, name in paper_terms(paper, concepts, cfg["author_positions"]).items():
            if key in generic:
                continue
            row = out.setdefault(key, {"adj": 0.0, "label": name, "likes": 0, "dismisses": 0})
            if action == "like":
                row["adj"] += cfg["like"]
                row["likes"] += 1
            else:
                row["adj"] -= cfg["dismiss"]
                row["dismisses"] += 1
    cap = cfg["max_adjustment"]
    for row in out.values():
        row["adj"] = max(-cap, min(cap, row["adj"]))
    return out


def effective(base, adj):
    return max(WEIGHT_MIN, min(WEIGHT_MAX, base + adj))


def load_context():
    """Graph weights and concepts, the current candidates, and saved paper snapshots."""
    import score as S  # imported here so score.py can import this module in turn
    weight, _, _, _, concepts = S.load_graph()
    data = load_json(CACHE_DIR / "collect_candidates.json", {"candidates": []})
    candidates = [c for c in data["candidates"]
                  if not any(a[0] in S.OWN_LAB for a in c["authors"])]
    return weight, concepts, candidates, load_json(SNAPSHOT_PATH, {})


def resolve(refs, candidates):
    """Turn numbers, OpenAlex IDs, DOIs, arXiv IDs or PMIDs into candidate records."""
    kept = [v for v in load_json(CACHE_DIR / "shortlist_verdicts.json", []) if v["verdict"] == "keep"]
    by_id = {c["id"]: c for c in candidates}
    index = {}
    for c in candidates:
        for k in (c["id"], c["doi"], c["arxiv"], c["pmid"]):
            if k:
                index[str(k).lower()] = c
    out = []
    for ref in refs:
        r = ref.strip().lower().removeprefix("https://doi.org/")
        if r.isdigit() and 1 <= int(r) <= len(kept) and r not in index:
            paper = by_id.get(kept[int(r) - 1]["id"])
        else:
            paper = index.get(r)
        if paper is None:
            paper = fetch_outside_paper(r)
        if paper is None:
            sys.exit(f"'{ref}' is not in the current candidate list, and OpenAlex has no paper "
                     "with that OpenAlex ID or DOI")
        out.append(paper)
    return out


def fetch_outside_paper(ref):
    """A paper the user read elsewhere, looked up in OpenAlex by OpenAlex ID or DOI."""
    import seed  # imported here: only this path needs the OpenAlex key
    if re.fullmatch(r"w\d+", ref):
        flt = f"openalex:{ref.upper()}"
    elif ref.startswith("10."):
        flt = f"doi:{ref}"
    else:
        return None
    seed.API_KEY = os.environ.get("OPENALEX_API_KEY") or sys.exit("OPENALEX_API_KEY is not set")
    found = seed.api_get("/works", filter=flt,
                         select=seed.WORK_FIELDS + ",abstract_inverted_index")["results"]
    if not found:
        return None
    work = found[0]
    paper = seed.slim(work)
    index = work.get("abstract_inverted_index") or {}
    words = sorted((pos, word) for word, positions in index.items() for pos in positions)
    paper["abstract"] = " ".join(word for _, word in words)
    known = load_json(CACHE_DIR / "arxiv_cache.json", {})
    paper["arxiv_categories"] = known.get(paper["arxiv"], []) if paper["arxiv"] else []
    paper["feeds"] = ["outside"]
    return paper


def show(conn, reacted, snapshots, weight, concepts, candidates, cfg, title):
    generic = generic_terms(candidates, concepts, cfg["generic_term_share"])
    adj = adjustments(reacted, snapshots, concepts, generic, cfg)
    print(f"\n{title}")
    for paper_id, action in reacted.items():
        name = snapshots.get(paper_id, {}).get("title", "(terms not saved)")
        print(f"  {action:8} {paper_id}  {name[:90]}")
    if not reacted:
        print("  no like or dismiss reactions yet")
        return
    skipped = {key: generic[key] for pid in reacted if pid in snapshots
               for key in paper_terms(snapshots[pid], concepts, cfg["author_positions"])
               if key in generic}
    print(f"\nterms adjusted: {len(adj)}   (like +{cfg['like']}, dismiss -{cfg['dismiss']}, "
          f"cap +/-{cfg['max_adjustment']})")
    by_kind = Counter(k[0] for k in adj)
    print("  by kind: " + ", ".join(f"{k} {n}" for k, n in by_kind.most_common()))
    in_graph = sum(1 for k in adj if k in weight)
    print(f"  already in the graph: {in_graph}; new to the graph (base weight 0): {len(adj) - in_graph}")
    print(f"\n  {'kind':15} {'base':>6} {'adj':>6} {'effective':>9}  term")
    ranked = sorted(adj.items(), key=lambda kv: (-abs(kv[1]["adj"]), kv[0][0], kv[1]["label"]))
    for key, row in ranked[:40]:
        base = weight.get(key, 0.0)
        print(f"  {key[0]:15} {base:>6.2f} {row['adj']:>+6.2f} {effective(base, row['adj']):>9.2f}  {row['label']}")
    if len(ranked) > 40:
        print(f"  ... and {len(ranked) - 40} more")
    if skipped:
        print("\nskipped as generic (over "
              f"{cfg['generic_term_share']:.0%}): " + ", ".join(
                  f"{v[1]} ({v[0]:.0%})" for v in sorted(skipped.values(), reverse=True)))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("action", choices=["like", "dismiss", "read", "remove", "show"])
    ap.add_argument("papers", nargs="*", help="summary number, OpenAlex ID, DOI, arXiv ID or PMID")
    ap.add_argument("--dry-run", action="store_true", help="show the effect without recording")
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    cfg = load_config()
    weight, concepts, candidates, snapshots = load_context()

    if args.action == "show" or args.dry_run:
        conn = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)
        extra = {}
        if args.dry_run and args.action in ("like", "dismiss"):
            for p in resolve(args.papers, candidates):
                extra[p["id"]] = args.action
                snapshots = {**snapshots, p["id"]: p}
        title = "DRY RUN, nothing recorded:" if args.dry_run else "current reactions:"
        show(conn, reactions(conn, extra), snapshots, weight, concepts, candidates, cfg, title)
        conn.close()
        return

    if not args.papers:
        ap.error(f"{args.action} needs at least one paper")
    papers = resolve(args.papers, candidates)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn = sqlite3.connect(DB_PATH)
    with conn:  # one transaction
        for p in papers:
            if args.action == "remove":
                n = conn.execute("DELETE FROM events WHERE paper_id = ? AND action IN "
                                 "('like', 'dismiss', 'read')", (p["id"],)).rowcount
                print(f"removed {n} reaction(s): {p['title'][:90]}")
                continue
            if args.action in ("like", "dismiss"):
                other = "dismiss" if args.action == "like" else "like"
                conn.execute("DELETE FROM events WHERE paper_id = ? AND action = ?", (p["id"], other))
            if conn.execute("SELECT 1 FROM events WHERE paper_id = ? AND action = ?",
                            (p["id"], args.action)).fetchone():
                print(f"already recorded: {args.action} {p['title'][:90]}")
            else:
                conn.execute("INSERT INTO events (paper_id, action, ts) VALUES (?, ?, ?)",
                             (p["id"], args.action, now))
                print(f"recorded: {args.action} {p['title'][:90]}")
            snapshots[p["id"]] = p
    SNAPSHOT_PATH.write_text(json.dumps(snapshots, ensure_ascii=False), encoding="utf-8")
    show(conn, reactions(conn), snapshots, weight, concepts, candidates, cfg, "current reactions:")
    conn.close()


if __name__ == "__main__":
    main()
