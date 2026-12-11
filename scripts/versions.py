"""Find other versions of the same paper (preprint vs published, or two records).

A candidate is treated as a version of a known paper when its title is nearly
identical AND the two share at least one OpenAlex author ID. Titles alone are
not enough, so two different papers with similar titles are not merged, and
authors are compared only by ID, never by name. Two guards against near-identical
titles of different papers (tested 2026-12-11):
  - the titles must contain the same numbers, roman numerals included
    ("UniProt ... in 2025" vs "in 2027"; "... (I)" vs "... (II)");
  - titles shorter than SHORT_TITLE words must match exactly
    ("DLAT: A Target Enabling Package" vs "FCER1G: A Target Enabling Package").

"Known" means: papers in the seed graph, papers already shown (the seen table)
and papers the user liked. Metadata for known papers outside the graph is
fetched from OpenAlex once and cached in cache/known_versions.json.

Usage:
  python scripts/versions.py    what-if: report the versions found among the
                                current candidates (cache/collect_candidates.json);
                                writes only the metadata cache
"""
import json
import os
import re
import sqlite3
import sys
import unicodedata
from difflib import SequenceMatcher

import seed
from seed import CACHE_DIR, DB_PATH

TITLE_RATIO = 0.90       # difflib ratio between normalised titles
MIN_SHARED_TOKENS = 3    # candidates must share this many long title words to be compared
SHORT_TITLE = 8          # titles with fewer words than this must match exactly
KNOWN_CACHE = CACHE_DIR / "known_versions.json"


def normalize(title):
    t = unicodedata.normalize("NFKD", title or "").encode("ascii", "ignore").decode().lower()
    t = re.sub(r"<[^>]+>", " ", t)            # stray markup in some titles
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return " ".join(t.split())


def long_tokens(norm):
    return {w for w in norm.split() if len(w) >= 5}


def load_known(conn):
    """{work_id: {"title", "authors": set, "date", "where", "why"}} for everything already known."""
    known = {}
    for wid, title, src in conn.execute("SELECT external_id, label, source FROM nodes WHERE type = 'paper'"):
        known[wid] = {"title": title, "authors": set(), "date": None, "where": None, "why": f"seed ({src})"}
    for wid, aid in conn.execute(
            "SELECT p.external_id, a.external_id FROM edges e JOIN nodes p ON p.id = e.src "
            "JOIN nodes a ON a.id = e.dst WHERE e.relation = 'authored_by' AND p.type = 'paper'"):
        known[wid]["authors"].add(aid)
    others = {r[0]: "already shown" for r in conn.execute("SELECT paper_id FROM seen")}
    others.update({r[0]: "liked" for r in conn.execute("SELECT paper_id FROM events WHERE action = 'like'")})
    cache = json.loads(KNOWN_CACHE.read_text(encoding="utf-8")) if KNOWN_CACHE.exists() else {}
    need = [w for w in others if w.startswith("W") and w not in known and w not in cache]
    if need:
        seed.API_KEY = os.environ.get("OPENALEX_API_KEY") or sys.exit("OPENALEX_API_KEY is not set")
        for w in seed.by_ids("/works", need, "id,title,authorships,publication_date,primary_location"):
            s = seed.slim(w)
            cache[s["id"]] = {"title": s["title"], "authors": [a[0] for a in s["authors"]],
                              "date": s["date"], "where": (s["journal"] or [None, None])[1]}
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        KNOWN_CACHE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    for wid, why in others.items():
        if wid in known:
            continue
        m = cache.get(wid)
        if m:
            known[wid] = {"title": m["title"], "authors": set(m["authors"]), "date": m["date"],
                          "where": m["where"], "why": why}
    return known


def _index(records):
    """Inverted index long-token -> ids, plus normalised titles."""
    norm, index = {}, {}
    for rid, r in records.items():
        n = normalize(r["title"])
        norm[rid] = n
        for tok in long_tokens(n):
            index.setdefault(tok, set()).add(rid)
    return norm, index


ROMAN = {"i", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix", "x"}


def numbers(norm):
    """Digits and stand-alone roman numerals: part (I) and part (II) are different papers."""
    return [t for t in norm.split() if t.isdigit() or t in ROMAN] + re.findall(r"\d+", norm)


def same_title(a, b):
    """Are two normalised titles close enough to be the same paper?"""
    if numbers(a) != numbers(b):
        return False, 0.0
    if min(len(a.split()), len(b.split())) < SHORT_TITLE:
        return a == b, 1.0 if a == b else 0.0
    ratio = SequenceMatcher(None, a, b).ratio()
    return ratio >= TITLE_RATIO, ratio


def _best_match(title, authors, norm, index, records, exclude=None):
    n = normalize(title)
    counts = {}
    for tok in long_tokens(n):
        for rid in index.get(tok, ()):
            counts[rid] = counts.get(rid, 0) + 1
    best = None
    for rid, k in counts.items():
        if rid == exclude or k < MIN_SHARED_TOKENS:
            continue
        ok, ratio = same_title(n, norm[rid])
        if not ok:
            continue
        shared = set(authors) & set(records[rid]["authors"])
        if shared and (best is None or ratio > best[1]):
            best = (rid, ratio, len(shared))
    return best


TYPE_RANK = {"article": 3, "review": 3, "conference-paper": 2, "preprint": 1}


def _rank(c):
    """Which record of a duplicate pair to keep: a journal article over a preprint over an abstract."""
    return (bool(c.get("journal")) and c["type"] in ("article", "review"),
            TYPE_RANK.get(c["type"], 0), c.get("date") or "")


def find_versions(candidates, known):
    """Return (versions of known papers, duplicate pairs within the candidates).

    versions:   [(candidate, known_id, title_ratio, shared_authors)]
    duplicates: [(kept candidate, dropped candidate, title_ratio, shared_authors)]
                the journal version is kept over a preprint; otherwise the earlier one.
    """
    knorm, kindex = _index(known)
    versions, rest = [], []
    for c in candidates:
        m = _best_match(c["title"], [a[0] for a in c["authors"]], knorm, kindex, known)
        if m:
            versions.append((c, *m))
        else:
            rest.append(c)
    recs = {c["id"]: {"title": c["title"], "authors": {a[0] for a in c["authors"]}} for c in rest}
    cnorm, cindex = _index(recs)
    by_id = {c["id"]: c for c in rest}
    duplicates, dropped = [], set()
    for c in rest:
        if c["id"] in dropped:
            continue
        m = _best_match(c["title"], recs[c["id"]]["authors"], cnorm, cindex, recs, exclude=c["id"])
        if not m or m[0] in dropped:
            continue
        other = by_id[m[0]]
        keep, drop = (c, other) if _rank(c) >= _rank(other) else (other, c)
        dropped.add(drop["id"])
        duplicates.append((keep, drop, m[1], m[2]))
    return versions, duplicates


def where(c):
    return (c.get("journal") or [None, None])[1] or ("arXiv" if c.get("arxiv") else c.get("type"))


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    data = json.loads((CACHE_DIR / "collect_candidates.json").read_text(encoding="utf-8"))
    conn = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)
    known = load_known(conn)
    conn.close()
    supp = [c for c in data["candidates"] if c["type"] == "supplementary-materials"]
    cands = [c for c in data["candidates"] if c["type"] != "supplementary-materials"]
    print(f"'supplementary-materials' records (not papers) set aside first: {len(supp)}")
    versions, duplicates = find_versions(cands, known)
    print(f"{len(cands):,} candidates ({data['window'][0]} to {data['window'][1]}) checked against "
          f"{len(known):,} known papers")
    print(f"\nversions of a known paper: {len(versions)}")
    for c, kid, ratio, shared in versions:
        k = known[kid]
        print(f"  [{ratio:.2f}, {shared} shared author(s)] {c['title'][:95]}")
        print(f"      candidate: {c['id']} {c['date']} {where(c)} [{', '.join(c['feeds'])}]")
        print(f"      known:     {kid} {k['date'] or ''} {k['where'] or ''} ({k['why']})")
    print(f"\nduplicate pairs within the candidates: {len(duplicates)}")
    for keep, drop, ratio, shared in duplicates:
        print(f"  [{ratio:.2f}, {shared} shared author(s)] {keep['title'][:95]}")
        print(f"      keep: {keep['id']} {keep['date']} {where(keep)}")
        print(f"      drop: {drop['id']} {drop['date']} {where(drop)}")


if __name__ == "__main__":
    main()
