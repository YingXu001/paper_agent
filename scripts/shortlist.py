"""Build the shortlist for abstract screening, and print papers with their abstracts.

Usage:
  python scripts/shortlist.py           build cache/shortlist.json from the scored
                                        candidates and print every paper with its abstract
  python scripts/shortlist.py --kept    print only the papers with a 'keep' verdict, with
                                        the identifiers needed to look up full text

The shortlist is the two lists chosen by score.py (field first, then methods),
numbered 1..N. Abstracts come from the candidate cache, or from OpenAlex for
papers that do not have one there. Nothing is written to the database.
"""
import argparse
import json
import os
import sys

import seed
from seed import CACHE_DIR


def abstract_text(index):
    words = sorted((pos, word) for word, positions in (index or {}).items() for pos in positions)
    return " ".join(word for _, word in words)


def build():
    scored = json.loads((CACHE_DIR / "collect_scored.json").read_text(encoding="utf-8"))
    cands = {c["id"]: c for c in json.loads(
        (CACHE_DIR / "collect_candidates.json").read_text(encoding="utf-8"))["candidates"]}
    picked = [s for s in scored if s.get("list") == "field"] + \
             [s for s in scored if s.get("list") == "methods"]
    extra = {}
    ids = [s["id"] for s in picked if s["id"].startswith("W")]
    if ids:
        seed.API_KEY = os.environ.get("OPENALEX_API_KEY") or sys.exit("OPENALEX_API_KEY is not set")
        for w in seed.by_ids("/works", ids, "id,ids,abstract_inverted_index"):
            extra[seed.short(w["id"])] = (abstract_text(w.get("abstract_inverted_index")),
                                          seed.short((w.get("ids") or {}).get("pmcid")))
    items = []
    for n, s in enumerate(picked, 1):
        c = cands[s["id"]]
        text, pmcid = extra.get(s["id"], ("", None))
        items.append({
            "n": n, "list": s["list"], "id": s["id"], "title": s["title"], "date": s["date"],
            "venue": (c["journal"] or [None, "arXiv" if c["arxiv"] else c["type"]])[1],
            "type": c["type"], "doi": s["doi"], "pmid": s["pmid"], "pmcid": pmcid,
            "arxiv": s["arxiv"], "score": s["score"], "method": s["method"],
            "cites_mine": s["cites_mine"], "cites_refs": s["cites_refs"],
            "abstract": c.get("abstract") or text,
        })
    (CACHE_DIR / "shortlist.json").write_text(json.dumps(items, ensure_ascii=False, indent=1),
                                              encoding="utf-8")
    return items


def show(items, kept_only):
    verdicts = {}
    path = CACHE_DIR / "shortlist_verdicts.json"
    if path.exists():
        verdicts = {v["id"]: v for v in json.loads(path.read_text(encoding="utf-8"))}
    for it in items:
        v = verdicts.get(it["id"])
        if kept_only and (v is None or v["verdict"] != "keep"):
            continue
        print(f"\n[{it['n']}] ({it['list']}) {it['title']}")
        print(f"  {it['date']} | {it['venue']} | {it['type']} | field score {it['score']:.2f}, "
              f"method score {it['method']:.2f} | cites yours: {it['cites_mine']}, "
              f"seed refs: {it['cites_refs']}")
        print(f"  ids: OpenAlex {it['id']} | DOI {it['doi']} | PMID {it['pmid']} | "
              f"PMCID {it['pmcid']} | arXiv {it['arxiv']}")
        if v:
            print(f"  verdict: {v['verdict']} ({v['reason']})")
        print("  " + (it["abstract"] or "NO ABSTRACT AVAILABLE"))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--kept", action="store_true", help="print only papers with a keep verdict")
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    if args.kept:
        items = json.loads((CACHE_DIR / "shortlist.json").read_text(encoding="utf-8"))
    else:
        items = build()
        n_field = sum(1 for i in items if i["list"] == "field")
        print(f"shortlist: {len(items)} papers ({n_field} field, {len(items) - n_field} methods); "
              f"{sum(1 for i in items if not i['abstract'])} without an abstract")
    show(items, args.kept)


if __name__ == "__main__":
    main()
