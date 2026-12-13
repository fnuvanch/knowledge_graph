<div align="center">

<img src="assets/hero-banner.png" alt="brain-graph-mcp — SQLite + FTS5 Knowledge Graph & Obsidian Memory for AI Agents" width="100%" />

<br />

[![CI](https://github.com/fnuvanch/knowledge_graph/actions/workflows/ci.yml/badge.svg)](https://github.com/fnuvanch/knowledge_graph/actions/workflows/ci.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![Zero Dependencies](https://img.shields.io/badge/dependencies-0%20(stdlib%20only)-10B981?style=flat-square)
![SQLite FTS5](https://img.shields.io/badge/SQLite-FTS5%20BM25-003B57?style=flat-square&logo=sqlite&logoColor=white)
![MCP 2025-06-18](https://img.shields.io/badge/MCP-2025--06--18-8B5CF6?style=flat-square)
![Obsidian Sync](https://img.shields.io/badge/Obsidian-two--way%20sync-7C3AED?style=flat-square&logo=obsidian&logoColor=white)
![License: MIT](https://img.shields.io/badge/license-MIT-F59E0B?style=flat-square)

<p>
  <strong>Turn any <a href="https://github.com/Graphify-Labs/graphify">Graphify</a> workspace graph into a 1–7 ms local SQLite + FTS5 knowledge base &amp; two-way Obsidian memory server for Antigravity, Claude Code, Claude Desktop, and Cursor.</strong>
</p>

<p>
  <a href="#-try-in-30-seconds">Quickstart</a> ·
  <a href="#-architecture">Architecture</a> ·
  <a href="#-mcp-tools--resources">12 MCP Tools</a> ·
  <a href="#-two-way-obsidian-memory">Obsidian Sync</a> ·
  <a href="#-benchmarks--security">Benchmarks &amp; Security</a> ·
  <a href="docs/SELF_HOSTING.md">Self-Hosting Guide</a>
</p>

</div>

---

## ✨ Why `brain-graph-mcp`?

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>⚡ Zero Cold-Start Context</h3>
      <p>Give every AI session instant architectural awareness across all your repos, cross-project links, god nodes, and spec-vs-code contradictions in <strong>1–7 ms</strong> — with <strong>~81.7× fewer tokens</strong> than stuffing raw files into context.</p>
    </td>
    <td width="50%" valign="top">
      <h3>📦 Zero External Dependencies</h3>
      <p>Pure <strong>Python 3.10+</strong> standard library (<code>sqlite3</code> + FTS5, <code>json</code>, <code>fcntl</code>, <code>pathlib</code>). No vector database, no Docker container, no native wheel headaches, and no API keys required.</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>💎 Two-Way Obsidian Memory</h3>
      <p>Agents save durable preferences, decisions, and notes via <code>brain_remember</code>; you edit, organize, or add plain bullets in <code>memories.md</code> inside Obsidian. Changes auto-sync into FTS5 and survive graph rebuilds.</p>
    </td>
    <td width="50%" valign="top">
      <h3>🛡️ Hardened for Autonomous Agents</h3>
      <p>Read-only SQLite (<code>mode=ro</code> + <code>PRAGMA query_only</code>), <strong>2.0s DoS timeout</strong>, <code>pragma_*</code> TVF blocking, symlink-safe sandboxed <code>brain_read</code>, secret guardrails on memory writes, and <strong>32K</strong> payload caps.</p>
    </td>
  </tr>
</table>

---

## ⚡ Try in 30 Seconds

Test everything locally against the bundled synthetic multi-project workspace (`atlas-api`, `nova-web`, `field-notes`) — no personal setup required:

```bash
# Option 1: Install globally with pipx (or uv tool)
pipx install "git+https://github.com/fnuvanch/knowledge_graph.git"
brain-graph demo

# Option 2: Run straight from a git clone with zero install
git clone https://github.com/fnuvanch/knowledge_graph.git
cd knowledge_graph
PYTHONPATH=src python3 -m brain_graph_mcp demo
```

<div align="center">
  <img src="assets/terminal-demo.svg" alt="brain-graph CLI demo showing status diagnostics, 2.1 ms camelCase FTS5 search, and shortest cross-project path" width="100%" />
</div>

---

## 🏗️ Architecture

<div align="center">
  <img src="assets/architecture.svg" alt="brain-graph-mcp 4-layer architecture: Workspace + Graphify -> SQLite FTS5 + Obsidian Memory -> MCP 2025-06-18 Server -> Antigravity, Claude Code, Claude Desktop, Cursor" width="100%" />
</div>

> Deep dive into table schemas, weighted BM25 ranking, and protocol compliance in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

---

## 🚀 Set Up on Your Own Workspace (5 Minutes)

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

### 3. Build your Graphify graph, initialize config & compile SQLite
```bash
cd /path/to/your/projects

# 1. Generate graphify-out/graph.json across your projects
graphify .

# 2. Scaffold brain-graph.json & auto-detect any Obsidian vault (.obsidian/)
brain-graph init --workspace /path/to/your/projects --owner "Your Name"

# 3. Compile atomic 0o600 SQLite + FTS5 database
brain-graph build --workspace /path/to/your/projects
```

### 4. Connect your AI client in one command
```bash
# Preview merged config safely without writing anything
brain-graph install --client claude --workspace /path/to/your/projects --dry-run

# Write config (merges safely + creates a timestamped .bak backup)
brain-graph install --client antigravity --workspace /path/to/your/projects
# Supported clients: antigravity | claude | claude-desktop | cursor
```

### 5. Verify health & keep it fresh
```bash
brain-graph status --workspace /path/to/your/projects --check
```

Whenever your repos change, re-run `graphify .` and `brain-graph build --workspace /path/to/your/projects`. Because `brain_graph.db` is swapped atomically (`os.replace()`), running MCP servers pick up the refreshed graph on the next query **without restarting your client**.

> For client config file paths (macOS / Linux / Windows), manual JSON snippets, and troubleshooting, see **[docs/SELF_HOSTING.md](docs/SELF_HOSTING.md)**.

---

## 💎 Two-Way Obsidian Memory

<div align="center">
  <img src="assets/obsidian-sync.svg" alt="Two-way sync between Obsidian vault/memories.md, brain_memories.db FTS5 index, and MCP memory tools" width="100%" />
</div>

1. **Agent writes:** Your LLM calls `brain_remember(content="...", category="decision", project="atlas-api")` to persist a `preference`, `fact`, `decision`, `goal`, or `project_note`.
2. **Human edits in Obsidian:** Open `memories.md` in Obsidian to edit, organize, delete, or add plain Markdown bullets (`- Prefer sliding-window rate limiting`).
3. **Automatic incremental sync:** On every read, search, or write, `MemoryStore` checks `(mtime_ns, size, ino)` and re-indexes edits into `brain_memories.db` with camelCase/snake_case FTS5 tokenization.
4. **Hybrid retrieval:** `brain_search` and `brain_about` surface relevant saved memories alongside graph nodes and extracted facts.

---

## 🧰 MCP Tools & Resources

<div align="center">
  <img src="assets/mcp-tools-grid.svg" alt="Overview of 12 MCP tools and 4 MCP resources exposed by brain-graph-mcp" width="100%" />
</div>

<details open>
<summary><strong>Full Reference: 12 MCP Tools &amp; 4 Resources</strong></summary>

### 12 Tools

| Tool | Mode | Purpose |
| --- | :---: | --- |
| `brain_about` | Read | Workspace overview: projects, hub nodes, open risks/contradictions, recent memories, staleness check |
| `brain_search` | Read | Weighted FTS5 BM25 search across nodes (camelCase/snake_case-aware), extracted facts, and memories |
| `brain_project` | Read | Deep dive on a single project: summary, god nodes, cross-project links, risks, and sibling projects |
| `brain_neighbors` | Read | 1-hop or 2-hop BFS neighborhood around a node ID, label, symbol, or project |
| `brain_path` | Read | Shortest BFS path between two nodes or projects (excludes `(external)` library hubs by default) |
| `brain_sql` | Read | Execute read-only `SELECT` / `WITH` / `EXPLAIN` queries against the graph schema |
| `brain_schema` | Read | Live table/view schema, row counts, and ready-to-run SQL recipes |
| `brain_read` | Read | Sandboxed line-range reader for workspace files (secrets &amp; binaries blocked) |
| `brain_recent` | Read | Timeline, status, and primary-language filter across workspace projects and dated nodes |
| `brain_memories` | Read | List or FTS5-search saved persistent memories filtered by category or project |
| `brain_remember` | Write | Save, update (`memory_id`), or supersede (`supersedes`) a persistent memory in `memories.md` |
| `brain_forget` | Write | Remove a persistent memory by `memory_id` from `memories.md` and its shadow FTS5 index |

### 4 Resources

| URI | Description |
| --- | --- |
| `brain://about` | Markdown workspace summary, hub nodes, risks, and memories |
| `brain://schema` | Live SQLite schema, counts, and SQL query recipes |
| `brain://risks` | Open risks and spec-vs-code contradictions (`contradicts`, `warns_about`) |
| `brain://memories` | Current persistent memories rendered from `memories.md` |

</details>

---

## 📊 Benchmarks & Security

<div align="center">
  <img src="assets/security-benchmarks.svg" alt="Performance benchmarks (1-7 ms FTS5, 81.7x token reduction) and 6-layer defense-in-depth security model" width="100%" />
</div>

- **Benchmarks** (measured on a multi-project ~5.8k-node Graphify workspace: **5,854 nodes**, **11,941 edges**, **86 hyperedges**, **333 communities** across 22 folders / 1,393 files): **1–7 ms** FTS5 search & view queries and **~81.7×** average token reduction vs. raw files.
- **Security highlights:**
  - **Read-only SQL:** `mode=ro`, `PRAGMA query_only = ON`, `PRAGMA busy_timeout = 2000`, `2.0s` `set_progress_handler()` DoS guard, `pragma_*` TVF blocking, and deterministic duplicate-column disambiguation (`id`, `id_2`).
  - **Sandboxed file reads:** `brain_read` resolves symlinks via `Path.resolve()` and blocks `.env*`, `*.pem`, `*.key`, `*.p12`, `id_rsa*`, `*secret*`, `*credential*`, `token.json`, `*.db`, `*.sqlite*`, custom `read_blocklist` globs, and binary files.
  - **Secret guardrail:** `brain_remember` blocks API keys (`sk-...`, `AIza...`, `ghp_...`, `github_pat_...`, `AKIA...`, `xox...`), JWTs, PEM private keys, and credentialed DB URLs before writing to disk.
  - **Payload & file hygiene:** `32,000`-char response caps with valid JSON truncation envelopes, strict RFC-8259 JSON (`allow_nan=False`), `0o600` SQLite permissions, and `fcntl.flock` atomic writes.

See [SECURITY.md](SECURITY.md) for the full threat model and vulnerability reporting.

---

## ⚙️ Configuration (`brain-graph.json`)

<details>
<summary><strong>Config precedence, environment variables &amp; schema reference</strong></summary>

Resolution precedence: **CLI flags > Environment variables > `brain-graph.json` > Auto-detected workspace/Obsidian defaults**

See [examples/brain-graph.example.json](examples/brain-graph.example.json) for a full starter template.

**Environment overrides:**
- `BRAIN_GRAPH_WORKSPACE`: Root directory of the multi-project workspace
- `BRAIN_GRAPH_GRAPH`: Path to Graphify `graph.json` (default: `<workspace>/graphify-out/graph.json`)
- `BRAIN_GRAPH_DB`: Path to compiled SQLite DB (default: `<workspace>/graphify-out/brain_graph.db`)
- `BRAIN_MEMORIES_MD`: Path to Obsidian `memories.md` (default: `<obsidian_vault>/memories.md` if `.obsidian/` is detected, else `<workspace>/memories.md`)
- `BRAIN_MEMORIES_DB`: Path to shadow FTS5 DB (default: `<workspace>/graphify-out/brain_memories.db`)
- `BRAIN_GRAPH_CONFIG`: Path to `brain-graph.json`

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

</details>

---

## 🗺️ Contributing & Roadmap

Contributions are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md).

- [ ] PyPI package release (`pipx install brain-graph-mcp`)
- [ ] Incremental graph-diff SQLite rebuilds without full re-import
- [ ] Optional Streamable HTTP transport alongside stdio

## 📄 License

MIT License — Copyright (c) 2026 fnuvanch. See [LICENSE](LICENSE).
