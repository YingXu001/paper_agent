"""Show how well each weekly batch matched the user's interests.

Reads the batch records written by record.py (runs/batches/*.json) and the
user's reactions in the events table. Read-only unless --csv is given.

Usage:
  python scripts/metrics.py          print the table
  python scripts/metrics.py --csv    also write runs/metrics.csv

Per batch:
  candidates   papers collected for the window
  shortlisted  papers shown for abstract screening (field + methods)
  kept         papers kept after screening and summarised
  liked / dismissed
               the user's reactions to papers of that batch, counted whenever
               they were recorded (so a batch's numbers can grow later)
  liked but skipped
               papers the screening skipped that the user liked anyway: a sign
               the screening criteria are too strict

Across all batches, "liked outside the pipeline" counts liked papers that no
batch ever showed: either already in the seed graph (the pipeline never shows
those again) or never shown at all (a sign of what collection or ranking misses).
"""
import argparse
import csv
import json
import sqlite3
import sys
from pathlib import Path

DATA_DIR = Path(r"C:\Users\fiona\paper_agent_data")
DB_PATH = DATA_DIR / "graph.db"
RUNS_DIR = DATA_DIR / "runs"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--csv", action="store_true", help="also write runs/metrics.csv")
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    batches = []
    for path in sorted((RUNS_DIR / "batches").glob("*.json")):
        batches.append(json.loads(path.read_text(encoding="utf-8")))
    conn = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)
    reaction = {}
    for pid, action in conn.execute(
            "SELECT paper_id, action FROM events WHERE action IN ('like', 'dismiss') ORDER BY ts, rowid"):
        reaction[pid] = action
    seed_papers = {r[0] for r in conn.execute("SELECT external_id FROM nodes WHERE type = 'paper'")}
    conn.close()

    rows = []
    shown = set()
    for b in batches:
        papers = b["papers"]
        shown |= {p["id"] for p in papers}
        kept = [p for p in papers if p["verdict"] == "keep"]
        lists = {p.get("list") for p in papers}
        row = {
            "window": f"{b['window'][0]} to {b['window'][1]}",
            "candidates": b.get("candidates"),
            "shortlisted": len(papers),
            "field": sum(1 for p in papers if p.get("list") == "field") if lists != {None} else None,
            "methods": sum(1 for p in papers if p.get("list") == "methods") if lists != {None} else None,
            "kept": len(kept),
            "liked": sum(1 for p in papers if reaction.get(p["id"]) == "like"),
            "dismissed": sum(1 for p in papers if reaction.get(p["id"]) == "dismiss"),
            "liked_but_skipped": sum(1 for p in papers
                                     if p["verdict"] == "skip" and reaction.get(p["id"]) == "like"),
        }
        rows.append(row)

    fmt = lambda v: "-" if v is None else f"{v:,}" if isinstance(v, int) else str(v)
    head = ["window", "candidates", "shortlisted", "field", "methods", "kept", "liked", "dismissed",
            "liked_but_skipped"]
    widths = [24, 10, 11, 5, 7, 4, 5, 9, 17]
    print("  ".join(h.rjust(w) if i else h.ljust(w) for i, (h, w) in enumerate(zip(head, widths))))
    for r in rows:
        print("  ".join(fmt(r[h]).rjust(w) if i else fmt(r[h]).ljust(w)
                        for i, (h, w) in enumerate(zip(head, widths))))
    if not rows:
        print("(no batch records yet)")

    liked = {pid for pid, a in reaction.items() if a == "like"}
    outside = liked - shown
    in_seed = outside & seed_papers
    print(f"\nreactions recorded: {len(liked)} like, "
          f"{sum(1 for a in reaction.values() if a == 'dismiss')} dismiss")
    print(f"liked outside the pipeline: {len(outside)} "
          f"({len(in_seed)} already in the seed graph, {len(outside - in_seed)} never shown)")
    kept_total = sum(r["kept"] for r in rows)
    liked_in = sum(r["liked"] for r in rows)
    if kept_total:
        print(f"share of kept papers later liked: {liked_in}/{kept_total}")

    if args.csv:
        out = RUNS_DIR / "metrics.csv"
        with out.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=head)
            w.writeheader()
            w.writerows(rows)
        print(f"\nwritten: {out}")


if __name__ == "__main__":
    main()
