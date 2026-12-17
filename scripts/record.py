"""Record the shortlisted papers and their screening verdicts in the database.

Reads cache/shortlist_verdicts.json (the abstract-stage verdicts) and
cache/collect_scored.json (scores). For each shortlisted paper:

  seen    one row: paper_id (OpenAlex ID, or arxiv:<id>), the furthest stage it
          reached (screened_skip, screened_keep, summarised) and the score that
          put it on its list (field score, or method score for the methods list)
  events  one row for the screening verdict: screen_keep or screen_skip.
          These are Claude's verdicts, not the user's reactions; they never
          change any weight.

When every paper in the current shortlist has a verdict, the run is marked
successful in runs/last_success.json beside the database; collect.py starts the
next window from there.

A kept paper counts as 'summarised' when the summaries file for the window
exists. Re-runnable: seen is keyed on paper_id, and a screening event is added
only if that paper does not already have one.
"""
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

DATA_DIR = Path(r"C:\Users\fiona\paper_agent_data")
DB_PATH = DATA_DIR / "graph.db"
CACHE_DIR = DATA_DIR / "cache"
RUNS_DIR = DATA_DIR / "runs"
SUMMARIES_DIR = DATA_DIR / "output" / "summaries"  # outside the repository since 2026-12-17


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    verdicts = json.loads((CACHE_DIR / "shortlist_verdicts.json").read_text(encoding="utf-8"))
    scored = {s["id"]: s for s in json.loads(
        (CACHE_DIR / "collect_scored.json").read_text(encoding="utf-8"))}
    window = json.loads((CACHE_DIR / "collect_candidates.json").read_text(encoding="utf-8"))["window"]
    summarised = (SUMMARIES_DIR / f"{window[0]}_to_{window[1]}.md").exists()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    conn = sqlite3.connect(DB_PATH)
    new_seen = changed = new_events = 0
    with conn:  # one transaction
        for v in verdicts:
            s = scored[v["id"]]
            score = s["method"] if v["list"] == "methods" else s["score"]
            stage = ("summarised" if summarised else "screened_keep") if v["verdict"] == "keep" \
                else "screened_skip"
            row = conn.execute("SELECT stage, score FROM seen WHERE paper_id = ?", (v["id"],)).fetchone()
            if row is None:
                conn.execute("INSERT INTO seen (paper_id, stage, score, ts) VALUES (?, ?, ?, ?)",
                             (v["id"], stage, score, now))
                new_seen += 1
            elif row[0] != stage or abs(row[1] - score) > 1e-9:
                conn.execute("UPDATE seen SET stage = ?, score = ?, ts = ? WHERE paper_id = ?",
                             (stage, score, now, v["id"]))
                changed += 1
            action = "screen_" + v["verdict"]
            if not conn.execute("SELECT 1 FROM events WHERE paper_id = ? AND action LIKE 'screen_%'",
                                (v["id"],)).fetchone():
                conn.execute("INSERT INTO events (paper_id, action, ts) VALUES (?, ?, ?)",
                             (v["id"], action, now))
                new_events += 1

    # Keep a record of what this batch showed, for scripts/metrics.py.
    cands_path = CACHE_DIR / "collect_candidates.json"
    n_cands = len(json.loads(cands_path.read_text(encoding="utf-8"))["candidates"]) if cands_path.exists() else None
    batch_dir = RUNS_DIR / "batches"
    batch_dir.mkdir(parents=True, exist_ok=True)
    (batch_dir / f"{window[0]}_to_{window[1]}.json").write_text(json.dumps({
        "window": window, "recorded_at": now, "candidates": n_cands,
        "papers": [{"id": v["id"], "list": v["list"], "verdict": v["verdict"], "title": v["title"]}
                   for v in verdicts]}, ensure_ascii=False, indent=1), encoding="utf-8")

    # A run counts as successful once every shortlisted paper has a verdict and is
    # recorded. The next run's window starts from this run's end (see collect.py).
    shortlist_path = CACHE_DIR / "shortlist.json"
    shortlist = json.loads(shortlist_path.read_text(encoding="utf-8")) if shortlist_path.exists() else []
    judged = {v["id"] for v in verdicts}
    unjudged = [it["n"] for it in shortlist if it["id"] not in judged]
    if shortlist and not unjudged:
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        (RUNS_DIR / "last_success.json").write_text(json.dumps({
            "start": window[0], "end": window[1], "recorded_at": now,
            "shortlisted": len(verdicts),
            "kept": sum(1 for v in verdicts if v["verdict"] == "keep")}), encoding="utf-8")
        print(f"run marked successful: the next window starts from {window[1]}")
    else:
        print("run NOT marked successful: "
              + (f"shortlist papers without a verdict: {unjudged}" if shortlist else "no shortlist found"))

    print(f"window {window[0]} to {window[1]}: {len(verdicts)} shortlisted papers")
    print(f"seen: {new_seen} added, {changed} updated; events: {new_events} added")
    print("seen by stage:", conn.execute(
        "SELECT stage, COUNT(*), ROUND(MIN(score), 2), ROUND(MAX(score), 2) FROM seen GROUP BY stage").fetchall())
    print("events by action:", conn.execute(
        "SELECT action, COUNT(*) FROM events GROUP BY action").fetchall())
    conn.close()


if __name__ == "__main__":
    main()
