"""Save the abstract-screening verdicts for the current shortlist.

Usage:
  python scripts/verdicts.py set 3 keep "NULISA panel in 307 patients; NPTXR is the hit"
  python scripts/verdicts.py set 9 skip "single-cell transcriptomics, not fluid proteomics"
  python scripts/verdicts.py list

A paper is given by its number in the shortlist (see shortlist.py). Verdicts are
kept in cache/shortlist_verdicts.json, which record.py loads into the database.
Verdicts for papers that are no longer in the shortlist are dropped. Setting a
verdict again replaces the earlier one. Nothing is written to the database here.
"""
import argparse
import json
import sys
from pathlib import Path

CACHE_DIR = Path(r"C:\Users\fiona\paper_agent_data\cache")
PATH = CACHE_DIR / "shortlist_verdicts.json"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("set")
    s.add_argument("number", type=int)
    s.add_argument("verdict", choices=["keep", "skip"])
    s.add_argument("reason")
    sub.add_parser("list")
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    shortlist = json.loads((CACHE_DIR / "shortlist.json").read_text(encoding="utf-8"))
    by_n = {it["n"]: it for it in shortlist}
    current = {it["id"] for it in shortlist}
    saved = json.loads(PATH.read_text(encoding="utf-8")) if PATH.exists() else []
    verdicts = {v["id"]: v for v in saved if v["id"] in current}

    if args.cmd == "set":
        it = by_n.get(args.number) or sys.exit(f"no paper numbered {args.number} in the shortlist")
        verdicts[it["id"]] = {"n": it["n"], "list": it["list"], "id": it["id"], "title": it["title"],
                              "doi": it["doi"], "pmid": it["pmid"], "arxiv": it["arxiv"],
                              "has_abstract": bool(it["abstract"]),
                              "verdict": args.verdict, "reason": args.reason.strip()}
        ordered = sorted(verdicts.values(), key=lambda v: by_n_index(v, shortlist))
        PATH.write_text(json.dumps(ordered, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"[{it['n']}] {args.verdict}: {it['title'][:90]}")

    keep = sum(1 for v in verdicts.values() if v["verdict"] == "keep")
    missing = [it["n"] for it in shortlist if it["id"] not in verdicts]
    print(f"verdicts: {keep} keep, {len(verdicts) - keep} skip, {len(missing)} still to judge"
          + (f" (numbers {missing})" if missing else ""))
    if args.cmd == "list":
        kept_n = 0
        for it in shortlist:
            v = verdicts.get(it["id"])
            tag = ""
            if v and v["verdict"] == "keep":
                kept_n += 1
                tag = f"  -> summary #{kept_n}"
            print(f"  [{it['n']:>2}] {(v['verdict'] if v else '----'):5} {it['title'][:80]}{tag}")
            if v:
                print(f"         {v['reason']}")


def by_n_index(v, shortlist):
    return next(i for i, it in enumerate(shortlist) if it["id"] == v["id"])


if __name__ == "__main__":
    main()
