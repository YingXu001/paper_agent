This project builds a personal paper-preference graph.
The database is C:\Users\fiona\paper_agent_data\graph.db (SQLite; structure in schema.sql).
Never create database files inside the project directory.

- Identify authors only by OpenAlex author ID or ORCID. Never match on name strings.
- Do not access Google Scholar. Metadata sources are the OpenAlex API, the pubmed MCP,
  and the arxiv MCP only.
- Read API keys only from environment variables (OPENALEX_API_KEY, NCBI_API_KEY).
- node_ids holds alternate IDs for any node type (doi / pmid / arxiv / openalex / orcid).
  Before inserting a paper, check node_ids for its DOI, PMID, and arXiv ID.
  Before inserting an author, check node_ids for its ORCID and OpenAlex author ID.
  On a match, merge into the existing node instead of creating a new one.
- Leave at least 3 seconds between requests to arXiv.
- All database writes go through re-runnable scripts under scripts/.
  Re-running a script must not create duplicate nodes.
- For identity confirmation or any change to weighting rules, show me the result
  and wait for my confirmation before proceeding.