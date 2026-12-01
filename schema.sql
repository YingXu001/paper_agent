CREATE TABLE nodes(
  id INTEGER PRIMARY KEY, type TEXT, label TEXT,
  external_id TEXT UNIQUE,      -- OpenAlex/MeSH/PMID/ORCID
  weight REAL DEFAULT 0, source TEXT, updated_at TEXT);
CREATE TABLE edges(src INTEGER, dst INTEGER, relation TEXT,
  UNIQUE(src, dst, relation));
CREATE TABLE node_ids(node_id INTEGER, scheme TEXT, value TEXT,
  UNIQUE(scheme, value));       -- alternate IDs for any node type
                                -- scheme: doi / pmid / arxiv / openalex / orcid
CREATE TABLE events(paper_id TEXT, action TEXT, ts TEXT);
CREATE TABLE seen(paper_id TEXT PRIMARY KEY, stage TEXT,
  score REAL, ts TEXT);