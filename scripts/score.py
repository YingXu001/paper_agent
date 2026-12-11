"""Score collected candidate papers against the preference graph.

Reads cache/collect_candidates.json (written by collect.py), the node weights
in graph.db and the user's reactions in the events table. Read-only: nothing is
written to the database. The ranked list is saved to cache/collect_scored.json.

Usage:
  python scripts/score.py
  python scripts/score.py --find msryzen             also show where matching titles rank and why
  python scripts/score.py --assume-like 1 17         what-if: rank as though these were liked
  python scripts/score.py --assume-dismiss 16        (nothing is recorded by either option)
  python scripts/score.py --include-seen             also rank papers already in the seen table

Papers from the owner's own lab are dropped before ranking (user, 2026-12-01):
any candidate with the owner, the lab head or a listed lab member as an author.
Papers already in the seen table are left out of the two lists.

Two lists come out (confirmed by the user on 2026-12-01):
  field list    all candidates ranked by the field score; top FIELD_QUOTA
  methods list  candidates allowed by the methods-list rule in score_config.json
                that are not in the field quota, ranked by the method score;
                top METHODS_QUOTA. Rule in force since 2026-12-11: any source,
                at least 2 concept groups, one of them foundational or agents
                (until then: arXiv papers only)

Field score (confirmed 2026-12-01):

  score = content + AUTHOR_COEF * author + citation + ARXIV_COEF * arxiv

  content   average of the parts the paper has:
              topics    mean weight of its OpenAlex topics (a topic not in the graph counts 0)
              keywords  mean of its 3 highest keyword weights
              MeSH      mean of its 3 highest MeSH weights (only if it has MeSH terms)
            A paper OpenAlex has not indexed yet has none of these; its title is
            matched against graph keyword labels instead.
  author    highest weight among its authors that are in the graph (followed authors = 3)
  citation  1 per paper of the owner's that it cites (at most CITE_MINE_MAX), plus
            CITE_REF_EACH per seed reference it cites (at most CITE_REF_MAX)
  arxiv     mean weight of its arXiv categories

Method score (confirmed by the user on 2026-12-01):

  method = concepts + ARXIV_COEF * arxiv + AUTHOR_COEF * author + reference part of citation

  concepts  for each concept group, the highest weight among its terms found in
            the paper's title or abstract; the groups are summed.
            Terms and weights are 'concept' nodes in the graph (source='manual',
            loaded from concepts.txt by load_concepts.py), not constants here.
            A term matches as a whole word or phrase; a trailing * makes it a stem.

Feedback (rule confirmed 2026-12-01, numbers in feedback_config.json, logic in
feedback.py): every weight above is the node's stored weight plus the
adjustment from the user's like / dismiss reactions, computed afresh on each
run and kept within -1 to 3. A term that is not in the graph starts from 0, so
feedback can introduce it. Stored weights are never changed.
"""
import argparse
import json
import re
import sqlite3
import sys
from collections import Counter

import feedback as F
from seed import CACHE_DIR, DB_PATH, LAB_HEAD, LAB_MEMBERS, SELF_AUTHOR

OWN_LAB = {SELF_AUTHOR, LAB_HEAD, *LAB_MEMBERS}

AUTHOR_COEF = 0.5
ARXIV_COEF = 0.5
CITE_MINE_MAX = 2.0
CITE_REF_EACH = 0.1
CITE_REF_MAX = 1.0
TOP_K = 3
TITLE_KEYWORD_MIN_LEN = 8
FIELD_QUOTA = 20         # default number of papers passed on from each list;
METHODS_QUOTA = 10       # override per run with --field-quota / --methods-quota
QUOTA = {"field": FIELD_QUOTA, "methods": METHODS_QUOTA}
# Which candidates may enter the methods list; read from score_config.json in main().
SCORE_CONFIG_PATH = F.CONFIG_PATH.parent / "score_config.json"
METHODS_RULE = {"require_arxiv": True, "required_groups": [], "min_groups": 0}
# Points for citing a paper the user liked, added to both scores; read from score_config.json.
LIKED_CITE = {"each": 0.0, "max": 0.0}


def term_regex(term):
    """Whole word or phrase; a trailing * turns the last word into a stem."""
    stem = term.endswith("*")
    body = r"\s+".join(re.escape(w) for w in term.rstrip("*").split())
    return re.compile(r"(?<!\w)" + body + (r"\w*" if stem else "") + r"(?!\w)", re.IGNORECASE)


def load_graph():
    conn = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)
    weight = {(t, e): w for t, e, w in conn.execute("SELECT type, external_id, weight FROM nodes")}
    keyword_labels = [(lab.lower(), w) for lab, w in conn.execute(
        "SELECT label, weight FROM nodes WHERE type = 'keyword' AND weight > 0")
        if len(lab) >= TITLE_KEYWORD_MIN_LEN]
    mine = {r[0] for r in conn.execute("SELECT external_id FROM nodes WHERE source = 'tier_A'")}
    refs = {r[0] for r in conn.execute("SELECT external_id FROM nodes WHERE source = 'tier_B'")}
    concepts = [(group, term, w, term_regex(term)) for group, term, w in conn.execute(
        "SELECT g.label, n.label, n.weight FROM nodes n "
        "JOIN edges e ON e.src = n.id AND e.relation = 'in_group' "
        "JOIN nodes g ON g.id = e.dst WHERE n.type = 'concept' ORDER BY g.id, n.id")]
    conn.close()
    return weight, keyword_labels, mine, refs, concepts


def with_feedback(weight, concepts, adj):
    """Return copies of the weights and concepts with the feedback adjustments added."""
    out = dict(weight)
    for key, row in adj.items():
        out[key] = F.effective(weight.get(key, 0.0), row["adj"])
    new_concepts = [(g, term, out.get(("concept", "concept:" + term), w), rx)
                    for g, term, w, rx in concepts]
    return out, new_concepts


def top_mean(values, pad_to):
    """Mean of the TOP_K highest values; missing slots up to pad_to count as 0."""
    best = sorted(values, reverse=True)[:TOP_K]
    n = min(TOP_K, pad_to)
    return sum(best) / n if n else 0.0


def match_concepts(c, concepts):
    """Return {group: (weight, term, where)} for the best-weighted matched term per group."""
    title, abstract = c["title"], c.get("abstract") or ""
    best = {}
    for group, term, w, rx in concepts:
        where = "title" if rx.search(title) else "abstract" if rx.search(abstract) else None
        if where and (group not in best or w > best[group][0]):
            best[group] = (w, term, where)
    return best


def score(c, weight, keyword_labels, mine, refs, concepts, liked=frozenset()):
    parts = []
    if c["topics"]:
        parts.append(sum(weight.get(("topic", t[0]), 0.0) for t in c["topics"]) / len(c["topics"]))
    if c["keywords"]:
        kw = [weight[("keyword", k[0])] for k in c["keywords"] if ("keyword", k[0]) in weight]
        parts.append(top_mean(kw, len(c["keywords"])))
    if c["mesh"]:
        ms = [weight[("mesh", m["ui"])] for m in c["mesh"] if ("mesh", m["ui"]) in weight]
        parts.append(top_mean(ms, len(c["mesh"])))
    if not c["topics"] and not c["keywords"]:
        title = c["title"].lower()
        hits = [w for lab, w in keyword_labels if lab in title]
        parts.append(top_mean(hits, TOP_K))
    content = sum(parts) / len(parts) if parts else 0.0
    author = max((weight.get(("author", a[0]), 0.0) for a in c["authors"]), default=0.0)
    n_mine = len(set(c["refs"]) & mine)
    n_refs = len(set(c["refs"]) & refs)
    ref_part = min(CITE_REF_MAX, CITE_REF_EACH * n_refs)
    citation = min(CITE_MINE_MAX, float(n_mine)) + ref_part
    cats = [weight.get(("arxiv_category", "arxiv:" + x), 0.0) for x in c.get("arxiv_categories", [])]
    arxiv = sum(cats) / len(cats) if cats else 0.0
    # a paper citing one of the user's liked papers is a likely follow-up to it
    n_liked = len(set(c["refs"]) & liked)
    liked_part = min(LIKED_CITE["max"], LIKED_CITE["each"] * n_liked)
    total = content + AUTHOR_COEF * author + citation + ARXIV_COEF * arxiv + liked_part
    matched = match_concepts(c, concepts)
    concept_pts = sum(m[0] for m in matched.values())
    method = concept_pts + ARXIV_COEF * arxiv + AUTHOR_COEF * author + ref_part + liked_part
    return {"score": total, "content": content, "author": author, "citation": citation,
            "arxiv": arxiv, "cites_mine": n_mine, "cites_refs": n_refs, "ref_part": ref_part,
            "cites_liked": n_liked, "liked_part": liked_part,
            "method": method, "concepts": concept_pts,
            "matched": {g: {"weight": m[0], "term": m[1], "where": m[2]} for g, m in matched.items()}}


def methods_eligible(c):
    """May this candidate enter the methods list under the rule in METHODS_RULE?"""
    groups = set(c["s"]["matched"])
    if METHODS_RULE["require_arxiv"] and not c["arxiv"]:
        return False
    if len(groups) < METHODS_RULE["min_groups"]:
        return False
    required = set(METHODS_RULE["required_groups"])
    return not required or bool(groups & required)


def pick_lists(rows, skip):
    """Return (field list, methods list, every methods-eligible row by method score)."""
    eligible = [c for c in rows if c["id"] not in skip]
    field = sorted(eligible, key=lambda c: -c["s"]["score"])[:QUOTA["field"]]
    in_field = {c["id"] for c in field}
    arxiv_rows = sorted((c for c in eligible if methods_eligible(c)),
                        key=lambda c: (-c["s"]["method"], -c["s"]["score"]))
    methods = [c for c in arxiv_rows if c["id"] not in in_field][:QUOTA["methods"]]
    return field, methods, arxiv_rows


def moved(c, before, key):
    """Text for how a paper's place and score changed against the no-feedback run."""
    if before is None:
        return ""
    old_rank, old = before.get(c["id"], (None, None))
    if old_rank is None:
        return f"   [new to the list; was {old:.2f}]" if old is not None else ""
    delta = c["s"][key] - old
    return f"   [was #{old_rank}, {delta:+.2f}]" if abs(delta) > 1e-9 else f"   [was #{old_rank}]"


def show_field(rows, before=None):
    for i, c in enumerate(rows, 1):
        s = c["s"]
        where = (c["journal"] or [None, "arXiv" if c["arxiv"] else c["type"]])[1]
        print(f"  #{i:<3}{s['score']:5.2f} = content {s['content']:.2f} + author {s['author']:.2f}x{AUTHOR_COEF}"
              f" + cite {s['citation']:.2f} ({s['cites_mine']} mine, {s['cites_refs']} refs)"
              f" + arxiv {s['arxiv']:.2f}x{ARXIV_COEF}"
              + (f" + liked {s['liked_part']:.1f} ({s['cites_liked']} cited)" if s["liked_part"] else "")
              + moved(c, before, 'score'))
        print(f"         {c['date']}  {c['title'][:120]}  ({where}) [{', '.join(c.get('feeds', []))}]")


def show_method(c, rank=None, before=None):
    s = c["s"]
    head = f"  #{rank:<4}" if rank else "  "
    print(f"{head}{s['method']:5.2f} = concepts {s['concepts']:.1f} + arxiv {s['arxiv']:.2f}x{ARXIV_COEF}"
          f" + author {s['author']:.2f}x{AUTHOR_COEF} + refs {s['ref_part']:.1f}"
          + (f" + liked {s['liked_part']:.1f} ({s['cites_liked']} cited)" if s["liked_part"] else "")
          + moved(c, before, 'method'))
    where = (c["journal"] or [None, "arXiv" if c["arxiv"] else c["type"]])[1]
    print(f"         {c['date']}  {c['title'][:120]}  ({where}) [{', '.join(c.get('feeds', []))}]")
    for g, m in s["matched"].items():
        print(f"           {g}: +{m['weight']:.1f}  '{m['term']}' in {m['where']}")
    if not c.get("abstract"):
        print("           (no abstract available: title only)")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--find", help="also show the rank and breakdown of titles containing this text")
    ap.add_argument("--assume-like", nargs="*", default=[], metavar="PAPER",
                    help="what-if: treat these papers as liked (not recorded)")
    ap.add_argument("--assume-dismiss", nargs="*", default=[], metavar="PAPER",
                    help="what-if: treat these papers as dismissed (not recorded)")
    ap.add_argument("--include-seen", action="store_true",
                    help="also rank papers already in the seen table")
    ap.add_argument("--field-quota", type=int, default=FIELD_QUOTA)
    ap.add_argument("--methods-quota", type=int, default=METHODS_QUOTA)
    ap.add_argument("--proposed", "--proposed-methods", dest="proposed", action="store_true",
                    help="what-if: apply the 'proposed' block of score_config.json; never saved")
    ap.add_argument("--no-save", action="store_true", help="do not save the ranking")
    args = ap.parse_args()
    QUOTA.update(field=args.field_quota, methods=args.methods_quota)
    score_cfg = F.load_json(SCORE_CONFIG_PATH, {})
    METHODS_RULE.update(score_cfg.get("methods_list", {}))
    LIKED_CITE.update(score_cfg.get("liked_citation", {}))
    if args.proposed:
        proposed = score_cfg.get("proposed") or sys.exit("score_config.json has no 'proposed' block to try")
        METHODS_RULE.update(proposed.get("methods_list", {}))
        LIKED_CITE.update(proposed.get("liked_citation", {}))
    sys.stdout.reconfigure(encoding="utf-8")
    data = json.loads((CACHE_DIR / "collect_candidates.json").read_text(encoding="utf-8"))
    weight, keyword_labels, mine, refs, concepts = load_graph()
    if not concepts:
        sys.exit("no concept nodes in the graph; run scripts/load_concepts.py first")
    everything = data["candidates"]
    own = [c for c in everything if any(a[0] in OWN_LAB for a in c["authors"])]
    candidates = [c for c in everything if not any(a[0] in OWN_LAB for a in c["authors"])]

    # feedback: reactions in the events table, plus any what-if reactions
    cfg = F.load_config()
    snapshots = F.load_json(F.SNAPSHOT_PATH, {})
    extra = {}
    for action, refs_ in (("like", args.assume_like), ("dismiss", args.assume_dismiss)):
        for p in F.resolve(refs_, candidates):
            extra[p["id"]] = action
            snapshots[p["id"]] = p
    conn = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)
    reacted = F.reactions(conn, extra)
    seen = {} if args.include_seen else dict(conn.execute("SELECT paper_id, stage FROM seen"))
    conn.close()
    skip = set(seen) | set(extra)
    generic = F.generic_terms(candidates, concepts, cfg["generic_term_share"])
    adj = F.adjustments(reacted, snapshots, concepts, generic, cfg)
    weight_fb, concepts_fb = with_feedback(weight, concepts, adj)
    keyword_labels_fb = keyword_labels  # title matching for unindexed papers keeps stored weights

    liked = frozenset(pid for pid, action in reacted.items() if action == "like")

    def run(w, cs):
        rows = [dict(c, s=score(c, w, keyword_labels_fb, mine, refs, cs, liked)) for c in candidates]
        rows.sort(key=lambda c: -c["s"]["score"])
        return rows

    rows = run(weight_fb, concepts_fb)
    field, methods, arxiv_rows = pick_lists(rows, skip)
    before_field = before_methods = None
    if adj:
        base_rows = run(weight, concepts)
        b_field, b_methods, _ = pick_lists(base_rows, skip)
        base = {c["id"]: c["s"] for c in base_rows}
        before_field = {c["id"]: (None, base[c["id"]]["score"]) for c in field}
        before_field.update({c["id"]: (i, c["s"]["score"]) for i, c in enumerate(b_field, 1)})
        before_methods = {c["id"]: (None, base[c["id"]]["method"]) for c in methods}
        before_methods.update({c["id"]: (i, c["s"]["method"]) for i, c in enumerate(b_methods, 1)})

    print(f"own-lab papers dropped: {len(own)}; already seen and left out of the lists: "
          f"{sum(1 for c in candidates if c['id'] in seen)}")
    scores = [c["s"]["score"] for c in rows]
    print(f"window {data['window'][0]} to {data['window'][1]}: {len(rows):,} candidates scored")
    q = lambda p: scores[min(len(scores) - 1, int(len(scores) * p))]
    print(f"field score: max {scores[0]:.2f}, top 1% >= {q(0.01):.2f}, top 5% >= {q(0.05):.2f}, "
          f"median {q(0.5):.2f}")
    n_real = len(reacted) - len(extra)
    print(f"feedback: {n_real} recorded reaction(s)"
          + (f", {len(extra)} assumed for this run only" if extra else "")
          + f"; {len(adj)} term weights adjusted, "
          f"{sum(1 for k in adj if k not in weight)} of them new to the graph")
    for pid, action in extra.items():
        print(f"   assumed {action}: {snapshots[pid]['title'][:100]}")

    print(f"\nfield list: top {len(field)} of {len(rows) - len(skip):,} "
          f"(score {field[-1]['s']['score']:.2f} and up)")
    show_field(field, before_field)
    if before_field:
        left = [c for c in b_field if c["id"] not in {x["id"] for x in field}]
        for c in left:
            print(f"  dropped out: {c['title'][:110]}")

    n_groups = len({c[0] for c in concepts})
    rule = ("arXiv papers only" if METHODS_RULE["require_arxiv"] else "any source") + (
        f", at least {METHODS_RULE['min_groups']} concept groups" if METHODS_RULE["min_groups"] else "") + (
        f", one of them {' or '.join(METHODS_RULE['required_groups'])}"
        if METHODS_RULE["required_groups"] else "")
    print(f"liked-paper citation bonus ({'PROPOSED' if args.proposed else 'in force'}): "
          f"{LIKED_CITE['each']} per liked paper cited, at most {LIKED_CITE['max']}; "
          f"{sum(1 for c in rows if c['s']['cites_liked'])} candidates cite a liked paper")
    print(f"\nmethods list ({'PROPOSED rule' if args.proposed else 'rule in force'}: {rule}): "
          f"top {len(methods)} of {len(arxiv_rows):,} eligible papers, using "
          f"{len(concepts)} concept terms in {n_groups} groups from the graph")
    for i, c in enumerate(methods, 1):
        show_method(c, rank=i, before=before_methods)
    if before_methods:
        left = [c for c in b_methods if c["id"] not in {x["id"] for x in methods}]
        for c in left:
            print(f"  dropped out: {c['title'][:110]}")
    last = methods[-1]["s"]["method"]
    dist = Counter(round(c["s"]["concepts"], 1) for c in arxiv_rows)
    print("  concept points across arXiv papers: "
          + ", ".join(f"{k}: {dist[k]}" for k in sorted(dist, reverse=True)))

    if args.find:
        needle = args.find.lower()
        print(f"\ntitles containing '{args.find}':")
        for i, c in enumerate(arxiv_rows, 1):
            if needle in c["title"].lower():
                show_method(c, rank=i)
                print(f"           rank {i} of {len(arxiv_rows)} arXiv papers; "
                      f"needs {last:.2f} to enter the top {METHODS_QUOTA}")

    if extra or args.proposed or args.no_save:
        print("\nWhat-if run: the saved ranking was left as it was.")
        return
    picked = {c["id"]: "field" for c in field}
    picked.update({c["id"]: "methods" for c in methods})
    out = CACHE_DIR / "collect_scored.json"
    # the score part named "arxiv" is saved as "arxiv_part" so it cannot hide the arXiv ID
    out.write_text(json.dumps([{**c["s"], "arxiv_part": c["s"]["arxiv"],
                                "id": c["id"], "title": c["title"], "date": c["date"],
                                "doi": c["doi"], "pmid": c["pmid"], "arxiv": c["arxiv"],
                                "feeds": c["feeds"], "list": picked.get(c["id"]),
                                "seen": seen.get(c["id"])}
                               for c in rows], ensure_ascii=False),
                   encoding="utf-8")
    print(f"\nsaved to {out}. The database was read, not written.")


if __name__ == "__main__":
    main()
