"""Seed the confirmed author nodes into the preference graph.

Re-runnable: each author is upserted on nodes.external_id (the OpenAlex author
ID) and each alternate ID on node_ids(scheme, value), so running this again
updates the existing rows instead of adding new ones.

Authors are resolved by ORCID only. If an ORCID lookup returns nothing, or
returns a different OpenAlex ID than the one confirmed by hand, the script
stops before writing anything.
"""
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path(r"C:\Users\fiona\paper_agent_data\graph.db")
SCHEMA_PATH = Path(__file__).resolve().parent.parent / "schema.sql"
OPENALEX = "https://api.openalex.org"

# Weighting rule approved by the user on 2026-11-30:
#   source='self'   -> weight 0  (the graph owner)
#   source='follow' -> weight 3  (authors the owner follows)
# Identities (ORCID -> OpenAlex author ID) confirmed by the user the same day.
# (ORCID, confirmed OpenAlex author ID, source, weight)
SEED_AUTHORS = [
    ("0009-0006-0387-2439", "A5109469747", "self", 0.0),    # Ying Xu
    ("0000-0001-8880-4764", "A5005779176", "follow", 3.0),  # James Zou
    ("0000-0001-8530-7228", "A5086052373", "follow", 3.0),  # Marinka Zitnik
]

# Split OpenAlex profiles confirmed to be the same person as a seeded author.
# Each is stored in node_ids (scheme='openalex') on that author's node, never
# as a node of its own.
# (primary OpenAlex author ID, alias OpenAlex author ID)
CONFIRMED_ALIASES = []

# Aliases the user later withdrew. Each is deleted from node_ids if present, so
# a database seeded by an earlier version of this script is brought in line.
# (primary OpenAlex author ID, alias OpenAlex author ID)
REMOVED_ALIASES = [
    # James Zou, Stanford preprint profile; confirmed 2026-11-30, withdrawn by
    # the user on 2026-12-01 (track only A5005779176)
    ("A5005779176", "A5004953153"),
]


def fetch_author_by_orcid(orcid, api_key):
    url = f"{OPENALEX}/authors/orcid:{orcid}?select=id,display_name,orcid&api_key={api_key}"
    req = urllib.request.Request(url, headers={"User-Agent": "paper-graph-script"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        sys.exit(f"OpenAlex returned HTTP {e.code} for ORCID {orcid}")


def resolve_all(api_key):
    """Return one dict per seed author, or exit if any identity check fails."""
    resolved = []
    for orcid, confirmed_id, source, weight in SEED_AUTHORS:
        author = fetch_author_by_orcid(orcid, api_key)
        if author is None:
            sys.exit(f"ORCID {orcid} returned nothing from OpenAlex. Nothing written.")
        openalex_id = author["id"].rsplit("/", 1)[-1]
        if openalex_id != confirmed_id:
            sys.exit(
                f"ORCID {orcid} now resolves to {openalex_id}, not the confirmed "
                f"{confirmed_id}. Nothing written; this needs re-confirmation."
            )
        resolved.append({
            "openalex_id": openalex_id,
            "orcid": orcid,
            "label": author["display_name"],
            "source": source,
            "weight": weight,
        })
    return resolved


def open_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    has_schema = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='nodes'"
    ).fetchone()
    if not has_schema:
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    return conn


def upsert_author(conn, author, now):
    """Insert or refresh the author node and return its nodes.id.

    weight is set only when the node is first created, so re-running this
    script never resets a weight that later scripts have changed.
    """
    conn.execute(
        """
        INSERT INTO nodes (type, label, external_id, weight, source, updated_at)
        VALUES ('author', :label, :openalex_id, :weight, :source, :now)
        ON CONFLICT(external_id) DO UPDATE SET
            label = excluded.label,
            source = excluded.source,
            updated_at = excluded.updated_at
        """,
        {**author, "now": now},
    )
    return conn.execute(
        "SELECT id FROM nodes WHERE external_id = ?", (author["openalex_id"],)
    ).fetchone()[0]


def link_id(conn, node_id, scheme, value):
    """Attach an alternate ID to a node. Fails if another node already owns it."""
    owner = conn.execute(
        "SELECT node_id FROM node_ids WHERE scheme = ? AND value = ?", (scheme, value)
    ).fetchone()
    if owner is None:
        conn.execute(
            "INSERT INTO node_ids (node_id, scheme, value) VALUES (?, ?, ?)",
            (node_id, scheme, value),
        )
    elif owner[0] != node_id:
        raise RuntimeError(
            f"{scheme}:{value} already belongs to node {owner[0]}, not node {node_id}"
        )


def main():
    api_key = os.environ.get("OPENALEX_API_KEY")
    if not api_key:
        sys.exit("OPENALEX_API_KEY is not set")

    authors = resolve_all(api_key)  # all network checks finish before any write
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    conn = open_db()
    with conn:  # one transaction: everything below is written, or none of it
        node_by_openalex = {}
        for author in authors:
            node_id = upsert_author(conn, author, now)
            node_by_openalex[author["openalex_id"]] = node_id
            link_id(conn, node_id, "orcid", author["orcid"])
        for primary_id, alias_id in CONFIRMED_ALIASES:
            link_id(conn, node_by_openalex[primary_id], "openalex", alias_id)
        for primary_id, alias_id in REMOVED_ALIASES:
            conn.execute(
                "DELETE FROM node_ids WHERE node_id = ? AND scheme = 'openalex' AND value = ?",
                (node_by_openalex[primary_id], alias_id),
            )

    sys.stdout.reconfigure(encoding="utf-8")
    print("nodes:")
    for row in conn.execute(
        "SELECT id, type, label, external_id, weight, source, updated_at "
        "FROM nodes WHERE type = 'author' ORDER BY id"
    ):
        print(" ", row)
    print("node_ids:")
    for row in conn.execute(
        "SELECT node_id, scheme, value FROM node_ids ORDER BY node_id, scheme, value"
    ):
        print(" ", row)
    conn.close()


if __name__ == "__main__":
    main()
