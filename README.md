# brain-graph-mcp

**Zero-dependency (Python >= 3.10 stdlib-only) SQLite + FTS5 knowledge graph compiler, Obsidian-synced persistent memory layer, and MCP stdio server.**

Turn any [Graphify](https://github.com/Graphify-Labs/graphify) workspace graph (`graphify-out/graph.json`) into a fast, read-only, security-hardened local knowledge base (`brain-graph`) for **Antigravity**, **Claude Code**, **Claude Desktop**, and **Cursor** — with 12 MCP tools, 4 MCP resources, camelCase/snake_case code symbol search, and two-way Obsidian `memories.md` sync.

---

## Why `brain-graph-mcp`?

- **Cold-start elimination:** Give every LLM session instant architectural context across all projects, cross-repo links, god nodes, and open contradictions in milliseconds.
- **Zero external dependencies:** Pure Python 3.10+ standard library (`sqlite3` + FTS5, `json`, `fcntl`, `pathlib`, `argparse`). No vector DBs, no native extensions, no API keys required.
- **Two-way Obsidian memory:** Agents save durable decisions, preferences, and project notes via `brain_remember`; humans edit or add plain bullets in `memories.md` inside Obsidian. Changes sync automatically.
- **Hardened for untrusted LLM queries:** Read-only SQLite connections, 2-second query timeouts, `pragma_*` TVF blocking, symlink-safe file reading, secret guardrails, and 32k-char payload caps.

---

## Try in 30 Seconds

Test everything locally against the bundled synthetic multi-project workspace (`atlas-api`, `nova-web`, `field-notes`) — no workspace setup required:

```bash
# Install with pipx or uv (or clone and run with PYTHONPATH=src)
pipx install "git+https://github.com/fnuvanch/knowledge_graph.git"

# Build and query the bundled demo graph in a temporary directory
brain-graph demo
```

Running directly from a git clone without installing:

```bash
git clone https://github.com/fnuvanch/knowledge_graph.git
cd knowledge_graph
PYTHONPATH=src python3 -m brain_graph_mcp demo
```

---

## Set Up on Your Own Workspace (5 Minutes)

### 1. Prerequisites

- **Python 3.10+** (with standard SQLite FTS5 support)
- **[Graphify](https://github.com/Graphify-Labs/graphify)** installed to generate `graphify-out/graph.json`
- *(Optional)* An **[Obsidian](https://obsidian.md/)** vault inside or alongside your workspace for visual editing of `memories.md`

### 2. Install `brain-graph-mcp`

```bash
# Option A: pipx (recommended)
pipx install "git+https://github.com/fnuvanch/knowledge_graph.git"

# Option B: uv tool
uv tool install "git+https://github.com/fnuvanch/knowledge_graph.git"

# Option C: editable install from a local clone
git clone https://github.com/fnuvanch/knowledge_graph.git
cd knowledge_graph
pip install -e .
# Or run without installing via: PYTHONPATH=src python3 -m brain_graph_mcp ...
```

### 3. Build your Graphify workspace graph

Run Graphify at the root of your projects directory to generate `graphify-out/graph.json`:

```bash
cd /path/to/your/projects
graphify .
```

### 4. Initialize `brain-graph.json`

Create a clean workspace config and auto-detect any Obsidian vault (`.obsidian/`):

```bash
brain-graph init --workspace /path/to/your/projects --owner "Your Name"
```

Pass `--vault /path/to/vault` if your Obsidian vault lives outside the workspace root, or `--force` to regenerate an existing `brain-graph.json`.

### 5. Compile the SQLite + FTS5 database

```bash
brain-graph build --workspace /path/to/your/projects
```

### 6. Connect your LLM client

```bash
# Preview the merged JSON without writing anything
brain-graph install --client claude --workspace /path/to/your/projects --dry-run

# Write config (safely merges and creates a timestamped .bak backup)
brain-graph install --client antigravity --workspace /path/to/your/projects
# Supported clients: antigravity | claude | claude-desktop | cursor
```

Restart your client so it loads the `brain-graph` MCP server.

### 7. Verify & open `memories.md` in Obsidian

```bash
brain-graph status --workspace /path/to/your/projects
```

`brain-graph status` checks Python `>= 3.10`, SQLite + FTS5 availability, config/graph/DB paths, node/edge counts, staleness, and your detected Obsidian vault. Open the reported `memories.md` path in Obsidian to view or edit persistent memories directly.

For full client config paths, manual JSON setup, and troubleshooting, see [docs/SELF_HOSTING.md](docs/SELF_HOSTING.md).

---

## Keeping the Graph Fresh

Whenever your repos or docs change meaningfully, refresh Graphify and rebuild the SQLite DB:

```bash
cd /path/to/your/projects
graphify .
brain-graph build --workspace /path/to/your/projects
```

`brain_about` and `brain-graph status` automatically compare `graph.json` (mtime + SHA-256) against the compiled database and flag when a rebuild is needed. Because `brain-graph build` replaces `brain_graph.db` atomically, connected MCP clients pick up the updated graph on the next query without a restart.

---

## Architecture

```mermaid
flowchart LR
    G["Graphify Graph<br/>(graph.json + manifest.json)"] --> B["Atomic SQLite Builder<br/>(0o600, FTS5 + views)"]
    B --> DB[("brain_graph.db")]
    OB["Obsidian Vault<br/>(memories.md)"] <--> MS["MemoryStore<br/>(flock + secret guardrail)"]
    MS <--> MDB[("brain_memories.db")]
    DB --> Q["BrainGraphDB<br/>(mode=ro, 2s timeout, sandbox)"]
    MDB --> Q
    Q --> S["MCP Stdio Server<br/>(12 tools, 4 resources)"]
    S --> C["Antigravity / Claude Code /<br/>Claude Desktop / Cursor"]
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for component details.

---

## Obsidian-Synced Persistent Memory Workflow

`brain-graph-mcp` bridges an Obsidian-friendly Markdown file (`memories.md`) with a shadow SQLite FTS5 index (`brain_memories.db`):

1. **Agent writes:** An LLM calls `brain_remember(content="...", category="decision", project="atlas-api")` to persist a `preference`, `fact`, `decision`, `goal`, or `project_note`.
2. **Human edits in Obsidian:** Open `memories.md` in Obsidian to edit, delete, or add plain Markdown bullets (`- Prefer sliding-window rate limiting`).
3. **Automatic incremental sync:** On every read, search, or write, `MemoryStore` checks `(mtime_ns, size, ino)` of `memories.md` and incrementally re-indexes changes into `brain_memories.db` with camelCase/snake_case FTS5 tokenization.
4. **Hybrid retrieval:** `brain_search` and `brain_about` surface relevant saved memories alongside graph nodes and extracted facts.

---

## Configuration (`brain-graph.json`)

Place a `brain-graph.json` in your workspace root (generated by `brain-graph init`; see [examples/brain-graph.example.json](examples/brain-graph.example.json)). Resolution precedence is:

**CLI flags > Environment variables > `brain-graph.json` > Auto-detected workspace/Obsidian defaults**

Environment overrides:
- `BRAIN_GRAPH_WORKSPACE`: Root directory of the multi-project workspace
- `BRAIN_GRAPH_GRAPH`: Path to Graphify `graph.json` (default: `<workspace>/graphify-out/graph.json`)
- `BRAIN_GRAPH_DB`: Path to compiled SQLite DB (default: `<workspace>/graphify-out/brain_graph.db`)
- `BRAIN_MEMORIES_MD`: Path to Obsidian `memories.md` (default: `<obsidian_vault>/memories.md` if `.obsidian/` is detected, else `<workspace>/memories.md`)
- `BRAIN_MEMORIES_DB`: Path to shadow FTS5 DB (default: `<workspace>/graphify-out/brain_memories.db`)
- `BRAIN_GRAPH_CONFIG`: Path to `brain-graph.json`

`brain-graph.json` keys:

| Key | Type | Description |
| --- | --- | --- |
| `owner` | `object` | `{ "name": "...", "aliases": [...], "node_ids": [...] }` for owner identity/career fact matching |
| `obsidian_vault` | `string \| null` | Relative or absolute path to Obsidian vault (auto-detected if omitted) |
| `fact_rules` | `object` | `career_relations`, `identity_relations`, `family_projects`, `exclude_risk_patterns`, `exclude_career_source_patterns` |
| `read_blocklist` | `string[]` | Extra glob patterns blocked by `brain_read` |
| `exclude_paths` | `string[]` | Directory names or relative path prefixes excluded from file walks |
| `project_status` | `object` | Map of project name to `active`, `legacy_archive`, `superseded`, or `placeholder` |
| `project_aliases` | `object` | Map of alias to canonical project name |
| `project_categories` | `object` | Map of project name to category label |

---

## MCP Tools & Resources

### 12 Tools

| Tool | Purpose |
| --- | --- |
| `brain_about` | Workspace overview: projects, hub nodes, open risks/contradictions, recent memories, staleness check |
| `brain_search` | Weighted FTS5 BM25 search across nodes (camelCase/snake_case-aware), extracted facts, and memories |
| `brain_project` | Deep dive on a single project: summary, god nodes, cross-project links, risks, and sibling projects |
| `brain_neighbors` | 1-hop or 2-hop BFS neighborhood around a node ID, label, symbol, or project |
| `brain_path` | Shortest BFS path between two nodes or projects (excludes `(external)` library hubs by default) |
| `brain_sql` | Execute read-only `SELECT` / `WITH` / `EXPLAIN` queries against the graph schema |
| `brain_schema` | Live table/view schema, row counts, and ready-to-run SQL recipes |
| `brain_read` | Sandboxed line-range reader for workspace files (secrets & binaries blocked) |
| `brain_recent` | Timeline, status, and primary-language filter across workspace projects and dated nodes |
| `brain_remember` | Save, update (`memory_id`), or supersede (`supersedes`) a persistent memory in `memories.md` |
| `brain_forget` | Remove a persistent memory by `memory_id` from `memories.md` and its shadow FTS5 index |
| `brain_memories` | List or FTS5-search saved persistent memories filtered by category or project |

### 4 Resources

| URI | Description |
| --- | --- |
| `brain://about` | Markdown workspace summary, hub nodes, risks, and memories |
| `brain://schema` | Live SQLite schema, counts, and SQL query recipes |
| `brain://risks` | Open risks and spec-vs-code contradictions (`contradicts`, `warns_about`) |
| `brain://memories` | Current persistent memories rendered from `memories.md` |

---

## Security Model

- **Read-only SQL hardening:** `brain_sql` opens SQLite with `mode=ro`, `PRAGMA query_only = ON`, and `PRAGMA busy_timeout = 2000`. Writes, DDL, `PRAGMA` statements, `pragma_*` table-valued functions, and stacked `;` statements are rejected.
- **Runaway query protection:** `conn.set_progress_handler()` aborts recursive CTEs or Cartesian joins after `2.0s` (`QueryTimeoutError`). Duplicate result columns are deterministically disambiguated (`id`, `id_2`).
- **Sandboxed file reads:** `brain_read` resolves symlinks via `Path.resolve()` and enforces `is_relative_to(workspace_root)`. Sensitive files (`.env*`, `*.pem`, `*.key`, `*.p12`, `id_rsa*`, `*secret*`, `*credential*`, `token.json`, `*.db`, `*.sqlite*`), custom `read_blocklist` globs, and binary files (NUL bytes) are blocked.
- **Secret guardrail on memories:** `brain_remember` rejects API keys (`sk-...`, `AIza...`, `ghp_...`, `github_pat_...`, `AKIA...`, `xox...`), JWTs, PEM private keys, and credentialed database URLs before writing to disk.
- **Payload caps & strict JSON:** Responses are capped at `32,000` chars (with valid JSON truncation envelopes for `format="json"`). All JSON output uses `allow_nan=False` (RFC-8259 compliant).
- **File permissions & atomic writes:** Compiled SQLite databases are written atomically via temp file + `os.replace()` with `0o600` permissions; memory writes use advisory `fcntl.flock` locking.

See [SECURITY.md](SECURITY.md) for full details and vulnerability reporting.

---

## Benchmarks

Measured on a multi-project ~5.8k-node Graphify workspace (**5,854 nodes**, **11,941 edges**, **86 hyperedges**, **333 communities** across 22 project folders / 1,393 files):

- **FTS5 search & view queries:** **1–7 ms** end-to-end latency in SQLite.
- **Token reduction:** **~81.7×** average token reduction (from Graphify's benchmark on the same corpus) compared to stuffing raw files into context.

---

## Contributing & Roadmap

Contributions are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md).

- PyPI release (`pipx install brain-graph-mcp`)
- Incremental graph-diff rebuilds without full re-import
- Optional HTTP/SSE transport alongside stdio

---

## License

MIT License — Copyright (c) 2026 fnuvanch. See [LICENSE](LICENSE).
