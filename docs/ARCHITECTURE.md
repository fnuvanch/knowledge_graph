# Architecture

`brain-graph-mcp` compiles a [Graphify](https://github.com/Graphify-Labs/graphify) knowledge graph (`graph.json`) into a hardened, read-only SQLite + FTS5 database and layers an Obsidian-synced persistent memory store on top, exposing both over MCP (stdio JSON-RPC 2.0, `2025-06-18`).

## Data Flow

![System Architecture & Data Flow](../assets/architecture.svg)

```mermaid
flowchart LR
    G["Graphify Outputs<br/>(graph.json, .graphify_labels.json, manifest.json)"] --> B["Builder<br/>(atomic temp-file + os.replace, 0o600)"]
    B --> DB[("brain_graph.db<br/>SQLite + FTS5")]
    M["Obsidian Vault<br/>(memories.md)"] <--> MS["MemoryStore<br/>(fcntl.flock + secret guardrail)"]
    MS <--> MDB[("brain_memories.db<br/>Shadow FTS5 Index")]
    DB --> Q["BrainGraphDB<br/>(mode=ro, 2s timeout, sandboxed reads)"]
    MDB --> Q
    Q --> MCP["MCP Stdio Server<br/>(12 tools, 4 resources, 32k cap)"]
    MCP --> CLIENTS["LLM Clients<br/>(Antigravity, Claude Code, Claude Desktop, Cursor)"]
```

## Components

1. **Graph Builder (`src/brain_graph_mcp/builder.py`)**
   - Reads `graph.json` (plus optional `.graphify_labels.json` and `manifest.json`).
   - Classifies nodes into workspace projects, `(root)`, and `(external)`.
   - Extracts grounded `profile_facts` (identity, career, project summaries, and `contradicts` / `warns_about` risk edges).
   - Expands camelCase/PascalCase (`useThemeColors` -> `useThemeColors use theme colors`) and snake_case (`build_report` -> `build_report build report`) tokens into `nodes_fts` and `facts_fts` (`porter unicode61`).
   - Builds into a temporary SQLite file, runs `PRAGMA integrity_check` and `PRAGMA foreign_key_check`, sets `0o600` permissions, and atomically swaps via `os.replace()`.

2. **Read-Only Query Engine (`src/brain_graph_mcp/query.py`)**
   - Opens `brain_graph.db` with `file:...?mode=ro`, `PRAGMA query_only = ON`, and `PRAGMA busy_timeout = 2000`.
   - Registers `conn.set_progress_handler()` (default `2.0s`) to abort runaway recursive CTEs or Cartesian joins (`QueryTimeoutError`).
   - Rejects writes, DDL, `PRAGMA` statements, `pragma_*` table-valued functions, and stacked `;` queries.
   - Disambiguates duplicate SQL result column names (`id`, `id_2`) so rows never lose columns.
   - Sandboxes `read_file()` via `Path.resolve().is_relative_to(workspace_root)`, blocking `.env*`, key/cert/credential files, SQLite DBs, extra `read_blocklist` patterns, and binary NUL-byte files.
   - Checks `graph.json` mtime/SHA-256 against `meta` for staleness warnings.

3. **Obsidian-Synced Memory Store (`src/brain_graph_mcp/memory.py`)**

   ![Two-Way Obsidian Memory Sync](../assets/obsidian-sync.svg)

   - Maintains `memories.md` as human-editable Markdown organized by category (`preference`, `fact`, `decision`, `goal`, `project_note`).
   - Syncs incrementally with `brain_memories.db` (FTS5) by checking `(mtime_ns, size, ino)` on every read, search, or write.
   - Uses advisory `fcntl.flock` locking and atomic `os.replace()` swaps.
   - Blocks common secret patterns (API keys, JWTs, PEM blocks, credentialed DB URLs) before touching disk.

4. **MCP Stdio Server (`src/brain_graph_mcp/mcp.py`)**
   - Zero-dependency JSON-RPC 2.0 server targeting MCP `2025-06-18` (with `2025-03-26` and `2024-11-05` compatibility).
   - Enforces strict `id` validation (`str` or `int` only), lifecycle gating (`initialize` required before `tools/*` or `resources/*`), and `allow_nan=False` RFC-8259 JSON serialization.
   - Caps all tool and resource payloads at `32,000` characters (`MAX_RESPONSE_CHARS`), returning valid JSON truncation envelopes when `format="json"`.

5. **Config, Installer & CLI (`config.py`, `installer.py`, `cli.py`)**
   - Resolves configuration with precedence: CLI flags > environment variables > `brain-graph.json` > auto-detected workspace/Obsidian vault defaults.
   - `brain-graph init` generates a starter `brain-graph.json` and auto-detects any top-level Obsidian vault (`.obsidian/`).
   - `brain-graph install` safely merges the `brain-graph` stdio entry into Antigravity, Claude Code, Claude Desktop, or Cursor config files with timestamped `.bak` backups and `--dry-run` support.
   - `brain-graph status` runs environment and workspace diagnostics (Python `>= 3.10`, SQLite + FTS5 availability, config/graph/DB paths, counts, staleness, Obsidian vault, and memory stats).
