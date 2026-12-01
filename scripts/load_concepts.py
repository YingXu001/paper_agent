"""Load the manual method concepts from concepts.txt into the graph.

Each term becomes a node (type='concept', source='manual') carrying its weight,
and each group a node (type='concept_group'), linked by an 'in_group' edge.

Re-runnable: nodes are upserted on external_id ('concept:<term>',
'concept_group:<group>'). A term's weight is written only when the node is
first created, so re-running never undoes a weight changed in the graph by
hand or by feedback. Pass --reset-weights to overwrite graph weights with the
file's. Terms removed from the file are reported but not deleted unless
--prune is given.
"""
import argparse
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path(r"C:\Users\fiona\paper_agent_data\graph.db")
CONCEPTS_PATH = Path(__file__).resolve().parent.parent / "concepts.txt"


def read_concepts():
    rows, seen = [], set()
    for n, line in enumerate(CONCEPTS_PATH.read_text(encoding="utf-8").splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) != 3 or not parts[0] or not parts[2]:
            sys.exit(f"concepts.txt line {n}: expected 'group | weight | term'")
        group, weight, term = parts[0], float(parts[1]), parts[2].lower()
        if term in seen:
            sys.exit(f"concepts.txt line {n}: term '{term}' appears twice")
        seen.add(term)
        rows.append((group, weight, term))
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--reset-weights", action="store_true",
                    help="overwrite weights in the graph with the file's")
    ap.add_argument("--prune", action="store_true",
                    help="delete concept nodes that are no longer in the file")
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    rows = read_concepts()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn = sqlite3.connect(DB_PATH)
    created = kept = 0
    with conn:  # one transaction
        node_id = lambda ext: (conn.execute(
            "SELECT id FROM nodes WHERE external_id = ?", (ext,)).fetchone() or [None])[0]
        group_id = {}
        for group in dict.fromkeys(r[0] for r in rows):
            ext = f"concept_group:{group}"
            if node_id(ext) is None:
                conn.execute("INSERT INTO nodes (type, label, external_id, weight, source, updated_at) "
                             "VALUES ('concept_group', ?, ?, 0, 'manual', ?)", (group, ext, now))
            group_id[group] = node_id(ext)
        for group, weight, term in rows:
            ext = f"concept:{term}"
            nid = node_id(ext)
            if nid is None:
                conn.execute("INSERT INTO nodes (type, label, external_id, weight, source, updated_at) "
                             "VALUES ('concept', ?, ?, ?, 'manual', ?)", (term, ext, weight, now))
                nid = node_id(ext)
                created += 1
            else:
                kept += 1
                if args.reset_weights:
                    conn.execute("UPDATE nodes SET weight = ?, updated_at = ? WHERE id = ?",
                                 (weight, now, nid))
            conn.execute("DELETE FROM edges WHERE src = ? AND relation = 'in_group' AND dst != ?",
                         (nid, group_id[group]))
            conn.execute("INSERT OR IGNORE INTO edges (src, dst, relation) VALUES (?, ?, 'in_group')",
                         (nid, group_id[group]))
        in_file = {f"concept:{r[2]}" for r in rows}
        extra = [r for r in conn.execute(
            "SELECT id, external_id FROM nodes WHERE type = 'concept'") if r[1] not in in_file]
        if args.prune:
            for nid, _ in extra:
                conn.execute("DELETE FROM edges WHERE src = ? OR dst = ?", (nid, nid))
                conn.execute("DELETE FROM nodes WHERE id = ?", (nid,))

    print(f"concepts.txt: {len(rows)} terms in {len(group_id)} groups; "
          f"created {created}, already present {kept}")
    if extra:
        print(("deleted" if args.prune else "in the graph but not in the file (left alone)")
              + ": " + ", ".join(e[1].split(":", 1)[1] for e in extra))
    file_weight = {r[2]: r[1] for r in rows}
    print(f"\n{'group':18} {'weight':>6}  term")
    for group, weight, term in conn.execute(
            "SELECT g.label, n.weight, n.label FROM nodes n "
            "JOIN edges e ON e.src = n.id AND e.relation = 'in_group' "
            "JOIN nodes g ON g.id = e.dst WHERE n.type = 'concept' ORDER BY g.id, n.id"):
        note = "" if abs(file_weight.get(term, weight) - weight) < 1e-9 else \
            f"   (file says {file_weight[term]})"
        print(f"{group:18} {weight:>6.2f}  {term}{note}")
    conn.close()


if __name__ == "__main__":
    main()
