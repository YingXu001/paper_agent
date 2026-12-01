"""Back up the preference graph database.

Copies graph.db to backups/graph-YYYY-MM-DD.db next to it and keeps only the
14 most recent dated copies. Re-runnable: a second run on the same day replaces
that day's copy. Only files named graph-YYYY-MM-DD.db are ever deleted.
"""
import re
import sqlite3
import sys
from datetime import date
from pathlib import Path

DB_PATH = Path(r"C:\Users\fiona\paper_agent_data\graph.db")
BACKUP_DIR = DB_PATH.parent / "backups"
KEEP = 14
NAME = re.compile(r"graph-\d{4}-\d{2}-\d{2}\.db")


def main():
    if not DB_PATH.exists():
        sys.exit(f"{DB_PATH} does not exist; nothing to back up")
    BACKUP_DIR.mkdir(exist_ok=True)
    target = BACKUP_DIR / f"graph-{date.today().isoformat()}.db"
    partial = target.with_suffix(".partial")

    # SQLite's own backup gives a consistent copy even if the database is in use.
    src = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)
    dst = sqlite3.connect(partial)
    with dst:
        src.backup(dst)
    ok = dst.execute("PRAGMA integrity_check").fetchone()[0]
    counts = [dst.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("nodes", "edges")]
    src.close()
    dst.close()
    if ok != "ok":
        partial.unlink()
        sys.exit(f"backup failed its integrity check ({ok}); nothing kept or deleted")
    partial.replace(target)

    copies = sorted(p for p in BACKUP_DIR.iterdir() if NAME.fullmatch(p.name))
    removed = copies[:-KEEP]
    for p in removed:
        p.unlink()

    print(f"backed up to {target}")
    print(f"  {target.stat().st_size:,} bytes, {counts[0]:,} nodes, {counts[1]:,} edges, integrity ok")
    print(f"copies kept ({len(copies) - len(removed)} of at most {KEEP}):")
    for p in copies[len(removed):]:
        print(f"  {p.name}  {p.stat().st_size:,} bytes")
    print("removed: " + (", ".join(p.name for p in removed) or "none"))


if __name__ == "__main__":
    main()
