"""Seed the preference graph from three tiers of papers.

  Tier A (coefficient 1.0)   the owner's own papers
  Tier B (coefficient 0.6)   papers referenced by Tier A
  Tier C (coefficient 0.35)  papers by the followed authors since 2023

Each paper becomes a node, with nodes and edges for its topics, keywords, MeSH
terms, authors, journal and arXiv categories, plus topic-MeSH and
topic-arXiv-category co-occurrence edges.

Usage:
  python scripts/seed.py                    dry run: fetch, compute, print. No database access.
  python scripts/seed.py --write --rule R   write to the database with rule R (literal | optimized)
  python scripts/seed.py --refresh          re-download from OpenAlex instead of using the cache

Re-runnable: nodes are upserted on nodes.external_id and on node_ids
(doi / pmid / arxiv / openalex / orcid), edges on their UNIQUE constraint.

All metadata comes from OpenAlex. Two gaps are filled from cache files that are
populated by hand through the pubmed and arxiv MCP servers (this script does
not call PubMed or arXiv itself):
  mesh_cache.json             {pmid: [{"ui": "D000544", "name": "...", "major": true}, ...]}
  arxiv_cache.json            {arxiv_id: ["cs.LG", ...]}
  arxiv_category_totals.json  {category: number of arXiv papers in it}
The dry run writes the PMIDs and arXiv IDs still missing from those caches to
mesh_missing_pmids.json and arxiv_missing_ids.json.
"""
import argparse
import json
import math
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

DATA_DIR = Path(r"C:\Users\fiona\paper_agent_data")
DB_PATH = DATA_DIR / "graph.db"
CACHE_DIR = DATA_DIR / "cache"
SCHEMA_PATH = Path(__file__).resolve().parent.parent / "schema.sql"
OPENALEX = "https://api.openalex.org"

SELF_AUTHOR = "A5109469747"
FOLLOWED_AUTHORS = ["A5005779176", "A5086052373"]  # James Zou, Marinka Zitnik
FOLLOW_WEIGHT = 3.0
# The owner's papers that OpenAlex files under other people's profiles
# (confirmed by the user on 2026-12-01).
# On these papers the listed profile is replaced by the owner's own author node.
# {doi: OpenAlex author ID that the owner's authorship is wrongly filed under}
SELF_EXTRA = {
    "10.1016/s1474-4422(26)00284-x": "A5152678289",
    "10.1038/s43587-025-00872-8": "A5074969305",
}
SELF_EXTRA_DOIS = list(SELF_EXTRA)
# Author profiles the user said to ignore. They get no node and no edges, and a
# node created for them by an earlier run is removed.
EXCLUDED_AUTHORS = {
    # OpenAlex gives these two the ORCID of another person; the user checked the
    # ORCID records on 2026-12-01 (they belong to Murat Bilgel and Johannes Levin).
    "A5109446003": "Yang An: carries Murat Bilgel's ORCID 0000-0001-5042-7422",
    "A5114002779": "Chengjie Xiong: carries Johannes Levin's ORCID 0000-0001-5092-4306",
}
# Members of the owner's own lab (Carlos Cruchaga's); the user said on
# 2026-12-01 that they need not be included as authors in the graph.
LAB_MEMBERS = {
    "A5106509296": "Menghan Liu: lab member",
    "A5048102822": "Muhammad Ali: lab member",
    "A5022603758": "Daniel Western: lab member",
    "A5108066746": "Jigyasha Timsina: lab member",
    "A5055177244": "Katherine Gong: lab member",
    "A5094318926": "Gyujin Heo: lab member",
    "A5056894334": "John Budde: lab member",
    "A5027569922": "Yike Chen: lab member",
}
EXCLUDED_AUTHORS.update(LAB_MEMBERS)
LAB_HEAD = "A5040490170"  # Carlos Cruchaga; kept in the graph as an author
TIER_C_FROM = "2023-01-01"

COEF = {"A": 1.0, "B": 0.6, "C": 0.35}
LIFT_MIN, LIFT_MAX = -1.0, 3.0

# --- settings used only by the "optimized" rule -----------------------------
SKIP_TYPES = {"erratum", "dataset", "software", "dissertation", "retraction", "paratext"}
MINOR_MESH_COUNT = 0.5   # a non-major MeSH term counts as half an occurrence
CONFIDENCE_K = 2.0       # confidence = n / (n + K), n = occurrences in the tier
# Demographic and species MeSH tags say nothing about what a paper is about;
# the optimized rule creates no node for them (approved by the user 2026-12-01).
MESH_STOPLIST = {
    "Humans", "Male", "Female", "Animals", "Mice", "Rats",
    "Infant, Newborn", "Infant", "Child, Preschool", "Child", "Adolescent",
    "Young Adult", "Adult", "Middle Aged", "Aged", "Aged, 80 and over",
}

MESH_SAMPLE_SIZE = 10000  # random PubMed-indexed OpenAlex works used for MeSH shares
MESH_SAMPLE_SEED = 20261201

WORK_FIELDS = ("id,doi,title,ids,type,publication_date,referenced_works,mesh,topics,"
               "keywords,locations,primary_location,authorships")
TERM_TYPES = ["topic", "keyword", "mesh", "author", "journal", "arxiv_category"]
RELATION = {"topic": "has_topic", "keyword": "has_keyword", "mesh": "has_mesh",
            "author": "authored_by", "journal": "published_in",
            "arxiv_category": "has_arxiv_category"}


# ----------------------------------------------------------------- OpenAlex
def api_get(path, **params):
    params["api_key"] = API_KEY
    url = f"{OPENALEX}{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": "paper-graph-script"})
    for attempt in range(6):
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = json.load(resp)
            time.sleep(0.12)
            return data
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < 5:
                time.sleep(2 ** attempt)
                continue
            sys.exit(f"OpenAlex HTTP {e.code} for {path} {params.get('filter', '')[:120]}")
        except (urllib.error.URLError, TimeoutError):
            if attempt == 5:
                raise
            time.sleep(2 ** attempt)


def paged(path, **params):
    cursor, out = "*", []
    while cursor:
        d = api_get(path, cursor=cursor, **{"per-page": 200}, **params)
        out += d["results"]
        cursor = d["meta"].get("next_cursor") if d["results"] else None
    return out


def by_ids(path, ids, select, key="openalex", size=50):
    out = []
    ids = sorted(ids)
    for i in range(0, len(ids), size):
        chunk = ids[i:i + size]
        out += api_get(path, filter=f"{key}:{'|'.join(chunk)}", select=select,
                       **{"per-page": 200})["results"]
    return out


def short(url):
    return url.rsplit("/", 1)[-1] if url else None


def norm_doi(doi):
    return re.sub(r"^https?://(dx\.)?doi\.org/", "", doi.strip(), flags=re.I).lower() if doi else None


def find_arxiv_id(work):
    texts = [(work.get("ids") or {}).get("arxiv") or "", work.get("doi") or ""]
    for loc in work.get("locations") or []:
        texts += [loc.get("landing_page_url") or "", loc.get("pdf_url") or ""]
    for t in texts:
        if "arxiv" not in t.lower():
            continue
        m = re.search(r"(\d{4}\.\d{4,5})", t) or re.search(r"abs/([a-z\-]+(?:\.[A-Z]{2})?/\d{7})", t)
        if m:
            return m.group(1)
    return None


def slim(work):
    """Keep only what the graph needs from an OpenAlex work."""
    ids = work.get("ids") or {}
    src = (work.get("primary_location") or {}).get("source") or {}
    mesh = {}
    for m in work.get("mesh") or []:
        cur = mesh.setdefault(m["descriptor_ui"], {"ui": m["descriptor_ui"],
                                                   "name": m["descriptor_name"], "major": False})
        cur["major"] = cur["major"] or bool(m.get("is_major_topic"))
    return {
        "id": short(work["id"]),
        "title": work.get("title") or "(untitled)",
        "type": work.get("type"),
        "date": work.get("publication_date"),
        "doi": norm_doi(work.get("doi")),
        "pmid": short(ids.get("pmid")),
        "arxiv": find_arxiv_id(work),
        "refs": [short(r) for r in work.get("referenced_works") or []],
        "topics": [[short(t["id"]), t["display_name"]] for t in work.get("topics") or []],
        "keywords": [["keywords/" + short(k["id"]), k["display_name"]]
                     for k in work.get("keywords") or []],
        "mesh": list(mesh.values()),
        "authors": [[short(a["author"]["id"]), a["author"].get("display_name") or "",
                     short(a["author"].get("orcid"))]
                    for a in work.get("authorships") or [] if a["author"].get("id")],
        "journal": ([short(src["id"]), src.get("display_name") or ""]
                    if src.get("id") and src.get("type") in ("journal", "conference") else None),
    }


def complete_authors(works):
    """List responses cut authorships at 100; refetch those works one by one."""
    for i, w in enumerate(works):
        if len(w.get("authorships") or []) >= 100:
            works[i] = api_get(f"/works/{short(w['id'])}", select=WORK_FIELDS)
    return works


def cached(name, build, refresh):
    path = CACHE_DIR / name
    if path.exists() and not refresh:
        return json.loads(path.read_text(encoding="utf-8"))
    data = build()
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return data


def read_optional(name, default):
    path = CACHE_DIR / name
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def fetch_seed_works():
    print("fetching Tier A ...", flush=True)
    a = paged("/works", filter=f"author.id:{SELF_AUTHOR}", select=WORK_FIELDS)
    for doi in SELF_EXTRA_DOIS:
        hits = api_get("/works", filter=f"doi:{doi}", select=WORK_FIELDS)["results"]
        if not hits:
            sys.exit(f"DOI {doi} not found in OpenAlex")
        a += hits
    a = {short(w["id"]): w for w in complete_authors(a)}
    ref_ids = {short(r) for w in a.values() for r in w.get("referenced_works") or []} - set(a)
    print(f"fetching Tier B ({len(ref_ids)} references) ...", flush=True)
    b = complete_authors(by_ids("/works", ref_ids, WORK_FIELDS))
    c = {}
    for author in FOLLOWED_AUTHORS:
        print(f"fetching Tier C ({author}) ...", flush=True)
        for w in complete_authors(paged(
                "/works", filter=f"author.id:{author},from_publication_date:{TIER_C_FROM}",
                select=WORK_FIELDS)):
            c[short(w["id"])] = w
    return {"fetched": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "A": [slim(w) for w in a.values()],
            "B": [slim(w) for w in b],
            "C": [slim(w) for w in c.values()],
            "B_requested": len(ref_ids)}


def fetch_mesh_sample():
    """MeSH descriptor counts in a random sample of PubMed-indexed OpenAlex works.

    OpenAlex cannot filter or group works by MeSH, so the OpenAlex-wide share of
    a descriptor is estimated as: share in this sample x share of works with a PMID.
    """
    print(f"sampling {MESH_SAMPLE_SIZE} PubMed-indexed works for MeSH shares ...", flush=True)
    counts, seen, page = Counter(), 0, 1
    while seen < MESH_SAMPLE_SIZE:
        d = api_get("/works", filter="has_pmid:true", sample=MESH_SAMPLE_SIZE,
                    seed=MESH_SAMPLE_SEED, select="id,mesh", page=page, **{"per-page": 200})
        if not d["results"]:
            break
        for w in d["results"]:
            seen += 1
            counts.update({m["descriptor_ui"] for m in w.get("mesh") or []})
        page += 1
    pmid_total = api_get("/works", filter="has_pmid:true", select="id",
                         **{"per-page": 1})["meta"]["count"]
    return {"sample_size": seen, "pmid_total": pmid_total, "counts": counts}


# ------------------------------------------------------------------ papers
def build_papers(seed, mesh_cache, arxiv_cache):
    """Return {work_id: paper}. A paper in several tiers keeps the highest one."""
    papers = {}
    cited_by = Counter(r for w in seed["A"] for r in set(w["refs"]))
    for tier in ("A", "B", "C"):
        for w in seed[tier]:
            if w["id"] in papers:
                continue
            p = dict(w, tier=tier, cited_by=cited_by.get(w["id"], 0))
            if p["doi"] in SELF_EXTRA:
                p["authors"] = [[SELF_AUTHOR, "Ying Xu", None] if a[0] == SELF_EXTRA[p["doi"]]
                                else a for a in p["authors"]]
            p["authors"] = [a for a in p["authors"] if a[0] not in EXCLUDED_AUTHORS]
            if not p["mesh"] and p["pmid"] and mesh_cache.get(p["pmid"]):
                p["mesh"] = mesh_cache[p["pmid"]]
            p["arxiv_categories"] = arxiv_cache.get(p["arxiv"], []) if p["arxiv"] else []
            p["terms"] = {
                "topic": {i: (n, 1.0) for i, n in p["topics"]},
                "keyword": {i: (n, 1.0) for i, n in p["keywords"]},
                "mesh": {m["ui"]: (m["name"], 1.0 if m["major"] else MINOR_MESH_COUNT)
                         for m in p["mesh"]},
                "author": {a[0]: (a[1], 1.0) for a in p["authors"]},
                "journal": {p["journal"][0]: (p["journal"][1], 1.0)} if p["journal"] else {},
                "arxiv_category": {"arxiv:" + c: (c, 1.0) for c in p["arxiv_categories"]},
            }
            papers[p["id"]] = p
    return papers


def fetch_baselines(papers, refresh):
    """Share of all OpenAlex works carrying each term, keyed (type, external_id)."""
    total = cached("openalex_total.json",
                   lambda: api_get("/works", select="id", **{"per-page": 1})["meta"]["count"],
                   refresh)
    ids = {t: set() for t in TERM_TYPES}
    for p in papers.values():
        for t in TERM_TYPES:
            ids[t].update(p["terms"][t])

    def counts(name, path, wanted, key, prefix=""):
        store = read_optional(name, {}) if not refresh else {}
        missing = [i for i in wanted if i not in store]
        if missing:
            print(f"fetching {len(missing)} {path.strip('/')} counts ...", flush=True)
            for r in by_ids(path, missing, "id,works_count", key=key):
                store[prefix + short(r["id"])] = r["works_count"]
            for i in missing:
                store.setdefault(i, None)
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            (CACHE_DIR / name).write_text(json.dumps(store), encoding="utf-8")
        return store

    topics = cached("topic_counts.json", lambda: {
        short(t["id"]): t["works_count"]
        for t in paged("/topics", select="id,works_count")}, refresh)
    keywords = counts("keyword_counts.json", "/keywords", ids["keyword"], "id", "keywords/")
    authors = counts("author_counts.json", "/authors", ids["author"], "openalex")
    journals = counts("journal_counts.json", "/sources", ids["journal"], "openalex")
    mesh = cached("mesh_sample.json", fetch_mesh_sample, refresh)
    arxiv_totals = read_optional("arxiv_category_totals.json", {})

    share = {}
    for t, store in (("topic", topics), ("keyword", keywords), ("author", authors),
                     ("journal", journals)):
        for i in ids[t]:
            if store.get(i):
                share[(t, i)] = store[i] / total
    pmid_share = mesh["pmid_total"] / total
    for ui in ids["mesh"]:
        # a descriptor absent from the sample is treated as seen half a time
        share[("mesh", ui)] = max(mesh["counts"].get(ui, 0), 0.5) / mesh["sample_size"] * pmid_share
    for i in ids["arxiv_category"]:
        n = arxiv_totals.get(i.split(":", 1)[1])
        if n:
            share[("arxiv_category", i)] = n / total
    return share, total


# ----------------------------------------------------------------- weights
def clip(x):
    return max(LIFT_MIN, min(LIFT_MAX, x))


def compute_weights(papers, share, rule):
    """Return {(type, external_id): info} with label, weight, raw lift and counts."""
    if rule == "optimized":
        used = [p for p in papers.values() if p["type"] not in SKIP_TYPES]
    else:
        used = list(papers.values())

    def paper_count(p):
        # optimized: a reference cited by several of the owner's papers counts more
        if rule == "optimized" and p["tier"] == "B":
            return math.sqrt(max(p["cited_by"], 1))
        return 1.0

    tier_n = defaultdict(float)                      # tier -> weighted paper count
    occ = defaultdict(lambda: defaultdict(float))    # term -> tier -> weighted occurrences
    raw = defaultdict(lambda: defaultdict(int))      # term -> tier -> number of papers
    label = {}
    for p in used:
        pc = paper_count(p)
        tier_n[p["tier"]] += pc
        for t in TERM_TYPES:
            for ext, (name, o) in p["terms"][t].items():
                if rule == "optimized" and t == "mesh" and name in MESH_STOPLIST:
                    continue
                key = (t, ext)
                label[key] = name
                occ[key][p["tier"]] += pc * (o if rule == "optimized" else 1.0)
                raw[key][p["tier"]] += 1

    out = {}
    pooled_n = sum(tier_n.values())
    for key in label:
        info = {"label": label[key], "papers": dict(raw[key]), "weight": 0.0,
                "lift": None, "has_baseline": key in share}
        if key in share:
            if rule == "literal":
                # one pooled share over all seed papers; coefficient of the best tier present
                lift = math.log(sum(occ[key].values()) / pooled_n / share[key])
                coef = max(COEF[t] for t in occ[key])
                info["lift"], info["weight"] = lift, coef * clip(lift)
            else:
                best = None
                for t, n in occ[key].items():
                    lift = math.log(n / tier_n[t] / share[key])
                    w = COEF[t] * clip(lift) * n / (n + CONFIDENCE_K)
                    if best is None or w > best[0]:
                        best = (w, lift)
                info["weight"], info["lift"] = best
        out[key] = info
    return out, {p["id"] for p in used}


# ------------------------------------------------------------------ report
def report(weights, used_ids, papers, rule):
    print(f"\n================ rule: {rule} ================")
    tiers = Counter(papers[i]["tier"] for i in used_ids)
    print(f"papers used: {len(used_ids)}  " + "  ".join(f"{t}={tiers[t]}" for t in "ABC"))
    by_type = Counter(k[0] for k in weights)
    print("term nodes: " + "  ".join(f"{t}={by_type[t]}" for t in TERM_TYPES))
    no_base = Counter(k[0] for k, v in weights.items() if not v["has_baseline"])
    if no_base:
        print("  no OpenAlex-wide baseline (weight 0): " + dict(no_base).__repr__())
    tm = {k: v for k, v in weights.items() if k[0] in ("topic", "mesh")}
    dist = Counter(round(v["weight"], 2) for v in tm.values())
    print(f"topic+MeSH weights: {len(tm)} nodes, {len(dist)} distinct values; most common: "
          + ", ".join(f"{w:.2f} x{n}" for w, n in dist.most_common(6)))
    top_w = max(v["weight"] for v in tm.values())
    print(f"  nodes tied at the top weight {top_w:.2f}: "
          f"{sum(1 for v in tm.values() if abs(v['weight'] - top_w) < 1e-9)}")

    def rows(items, n):
        ranked = sorted(items, key=lambda kv: (-kv[1]["weight"], -sum(kv[1]["papers"].values()),
                                               kv[1]["label"]))
        for (t, ext), v in ranked[:n]:
            pc = "/".join(str(v["papers"].get(x, 0)) for x in "ABC")
            print(f"  {v['weight']:6.3f}  lift {v['lift']:6.2f}  A/B/C {pc:>10}  "
                  f"{t:6} {v['label']}  [{ext}]")

    print("top 30 topic/MeSH:")
    rows(tm.items(), 30)
    skip = {SELF_AUTHOR, *FOLLOWED_AUTHORS}
    print("top 15 authors (excluding you and the two followed authors, who are fixed):")
    rows([(k, v) for k, v in weights.items()
          if k[0] == "author" and k[1] not in skip and v["has_baseline"]], 15)


# ---------------------------------------------------------------- database
class Graph:
    def __init__(self, conn, now):
        self.conn, self.now = conn, now
        self.by_ext = {}       # external_id -> node id
        self.source = {}       # node id -> source
        for nid, ext, source in conn.execute("SELECT id, external_id, source FROM nodes"):
            self.by_ext[ext] = nid
            self.source[nid] = source
        self.by_alt = {(s, v): n for n, s, v in
                       conn.execute("SELECT node_id, scheme, value FROM node_ids")}
        self.conflicts = 0

    def upsert(self, type_, label, ext, weight, source, alts=()):
        """Create or update a node, merging into an existing one on any shared ID."""
        alts = [(s, v) for s, v in alts if v]
        nid = self.by_ext.get(ext)
        for alt in alts:
            if nid is None:
                nid = self.by_alt.get(alt)
        if nid is None:
            nid = self.conn.execute(
                "INSERT INTO nodes (type, label, external_id, weight, source, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)", (type_, label, ext, weight, source, self.now)
            ).lastrowid
            self.by_ext[ext] = nid
            self.source[nid] = source
        elif self.source[nid] in ("self", "follow"):
            # the owner and followed authors keep their confirmed weight and source
            self.conn.execute("UPDATE nodes SET updated_at = ? WHERE id = ?", (self.now, nid))
        else:
            self.conn.execute(
                "UPDATE nodes SET label = ?, weight = ?, source = ?, updated_at = ? WHERE id = ?",
                (label, weight, source, self.now, nid))
            self.source[nid] = source
        for alt in alts:
            owner = self.by_alt.get(alt)
            if owner is None:
                self.conn.execute(
                    "INSERT INTO node_ids (node_id, scheme, value) VALUES (?, ?, ?)", (nid, *alt))
                self.by_alt[alt] = nid
            elif owner != nid:
                self.conflicts += 1
        return nid

    def edge(self, src, dst, relation):
        self.conn.execute(
            "INSERT OR IGNORE INTO edges (src, dst, relation) VALUES (?, ?, ?)",
            (src, dst, relation))


def write_db(papers, used_ids, weights):
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'nodes'").fetchone():
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    orcid = {a[0]: a[2] for p in papers.values() for a in p["authors"] if a[2]}
    with conn:  # one transaction
        for ext in EXCLUDED_AUTHORS:
            row = conn.execute("SELECT id FROM nodes WHERE external_id = ?", (ext,)).fetchone()
            if row:
                conn.execute("DELETE FROM edges WHERE src = ? OR dst = ?", (row[0], row[0]))
                conn.execute("DELETE FROM node_ids WHERE node_id = ?", (row[0],))
                conn.execute("DELETE FROM nodes WHERE id = ?", (row[0],))
        g = Graph(conn, now)
        term_node = {}
        for (t, ext), v in weights.items():
            alts = [("orcid", orcid.get(ext))] if t == "author" else []
            term_node[(t, ext)] = g.upsert(t, v["label"], ext, v["weight"], "seed", alts)
        conn.executemany(
            "UPDATE nodes SET weight = ?, source = 'follow', updated_at = ? WHERE external_id = ?",
            [(FOLLOW_WEIGHT, now, a) for a in FOLLOWED_AUTHORS])
        paper_node = {}
        for wid in sorted(used_ids):
            p = papers[wid]
            paper_node[wid] = g.upsert(
                "paper", p["title"], wid, COEF[p["tier"]], "tier_" + p["tier"],
                [("doi", p["doi"]), ("pmid", p["pmid"]), ("arxiv", p["arxiv"])])
        for wid, pid in paper_node.items():
            p = papers[wid]
            # terms without a node (the MeSH stoplist) get no edges
            wanted = set()
            for t in TERM_TYPES:
                for ext in p["terms"][t]:
                    if (t, ext) in term_node:
                        g.edge(pid, term_node[(t, ext)], RELATION[t])
                        wanted.add((term_node[(t, ext)], RELATION[t]))
            # drop term edges an earlier run made that this paper no longer has
            marks = ",".join("?" * len(RELATION))
            for dst, rel in conn.execute(
                    f"SELECT dst, relation FROM edges WHERE src = ? AND relation IN ({marks})",
                    (pid, *RELATION.values())).fetchall():
                if (dst, rel) not in wanted:
                    conn.execute("DELETE FROM edges WHERE src = ? AND dst = ? AND relation = ?",
                                 (pid, dst, rel))
            for other in ("mesh", "arxiv_category"):
                for topic in p["terms"]["topic"]:
                    for ext in p["terms"][other]:
                        if (other, ext) in term_node:
                            g.edge(term_node[("topic", topic)], term_node[(other, ext)], "cooccurs")
            if p["tier"] == "A":
                for ref in p["refs"]:
                    if ref in paper_node:
                        g.edge(pid, paper_node[ref], "cites")
        # A profile that only stood in for the owner on a misfiled paper is not a
        # seed author; remove its node if an earlier run of this script created it.
        for wrong in SELF_EXTRA.values():
            nid = g.by_ext.get(wrong)
            if nid is not None and ("author", wrong) not in weights:
                conn.execute("DELETE FROM edges WHERE src = ? OR dst = ?", (nid, nid))
                conn.execute("DELETE FROM node_ids WHERE node_id = ?", (nid,))
                conn.execute("DELETE FROM nodes WHERE id = ?", (nid,))
        conflicts = g.conflicts

    print("\nnode counts by type:")
    for row in conn.execute("SELECT type, COUNT(*) FROM nodes GROUP BY type ORDER BY 2 DESC"):
        print(f"  {row[0]:15} {row[1]}")
    print("edges:", conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0])
    if conflicts:
        print(f"alternate IDs already owned by another node (left as they were): {conflicts}")
    print("\n30 highest-weighted topic/MeSH nodes:")
    for row in conn.execute("SELECT weight, type, label, external_id FROM nodes "
                            "WHERE type IN ('topic', 'mesh') ORDER BY weight DESC, label LIMIT 30"):
        print(f"  {row[0]:6.3f}  {row[1]:6} {row[2]}  [{row[3]}]")
    print("\n15 highest-weighted authors:")
    for row in conn.execute("SELECT weight, source, label, external_id FROM nodes "
                            "WHERE type = 'author' ORDER BY weight DESC, label LIMIT 15"):
        print(f"  {row[0]:6.3f}  {row[1]:7} {row[2]}  [{row[3]}]")
    conn.close()


# -------------------------------------------------------------------- main
def main():
    global API_KEY
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--write", action="store_true", help="write to the database")
    ap.add_argument("--rule", choices=["literal", "optimized"], help="weighting rule (with --write)")
    ap.add_argument("--refresh", action="store_true", help="ignore the OpenAlex cache")
    args = ap.parse_args()
    if args.write and not args.rule:
        ap.error("--write needs --rule")
    API_KEY = os.environ.get("OPENALEX_API_KEY") or sys.exit("OPENALEX_API_KEY is not set")
    sys.stdout.reconfigure(encoding="utf-8")

    seed = cached("seed_works.json", fetch_seed_works, args.refresh)
    mesh_cache = read_optional("mesh_cache.json", {})
    arxiv_cache = read_optional("arxiv_cache.json", {})
    papers = build_papers(seed, mesh_cache, arxiv_cache)
    share, total = fetch_baselines(papers, args.refresh)

    tiers = Counter(p["tier"] for p in papers.values())
    print(f"\nOpenAlex data fetched {seed['fetched']}; OpenAlex total works {total:,}")
    print(f"papers: {len(papers)}  A={tiers['A']}  B={tiers['B']} "
          f"(of {seed['B_requested']} references)  C={tiers['C']}")
    need_mesh = sorted(p["pmid"] for p in papers.values()
                       if p["pmid"] and not p["mesh"] and p["pmid"] not in mesh_cache)
    need_arxiv = sorted(p["arxiv"] for p in papers.values()
                        if p["arxiv"] and p["arxiv"] not in arxiv_cache)
    with_arxiv = sum(1 for p in papers.values() if p["arxiv"])
    with_mesh = sum(1 for p in papers.values() if p["mesh"])
    print(f"MeSH: {with_mesh} papers have terms; {len(need_mesh)} have a PMID but no MeSH yet")
    print(f"arXiv: {with_arxiv} papers have an arXiv ID; {len(need_arxiv)} have no categories yet")
    (CACHE_DIR / "mesh_missing_pmids.json").write_text(json.dumps(need_mesh), encoding="utf-8")
    (CACHE_DIR / "arxiv_missing_ids.json").write_text(json.dumps(need_arxiv), encoding="utf-8")

    if args.write:
        weights, used = compute_weights(papers, share, args.rule)
        write_db(papers, used, weights)
        # when the seed was last rebuilt, for the Sunday reminder (see WEEKLY.md)
        runs = DATA_DIR / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        (runs / "last_seed.json").write_text(json.dumps({
            "written_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "openalex_fetched": seed["fetched"], "rule": args.rule,
            "papers": dict(Counter(p["tier"] for p in papers.values())),
            "missing_mesh": len(need_mesh), "missing_arxiv_categories": len(need_arxiv)}), encoding="utf-8")
    else:
        for rule in ("literal", "optimized"):
            weights, used = compute_weights(papers, share, rule)
            report(weights, used, papers, rule)
        print("\nDry run only: the database was not opened.")


if __name__ == "__main__":
    main()
