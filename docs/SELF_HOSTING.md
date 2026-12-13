# Self-Hosting & Obsidian Guide

This guide walks through setting up `brain-graph-mcp` on your own local projects workspace and connecting it to Obsidian and your AI coding clients.

---

## 1. Prerequisites

- **Python 3.10+** with standard `sqlite3` compiled with FTS5 (included in standard Python builds on macOS, Linux, and Windows).
- **[Graphify](https://github.com/Graphify-Labs/graphify)** to extract your workspace's `graphify-out/graph.json`.
- *(Optional)* **[Obsidian](https://obsidian.md/)** pointing at a vault inside (or alongside) your projects folder for two-way `memories.md` editing.

---

## 2. Install `brain-graph-mcp`

Choose any installation method:

```bash
# Option A: pipx (recommended for isolated CLI install)
pipx install "git+https://github.com/fnuvanch/knowledge_graph.git"

# Option B: uv tool
uv tool install "git+https://github.com/fnuvanch/knowledge_graph.git"

# Option C: local clone + editable install
git clone https://github.com/fnuvanch/knowledge_graph.git
cd knowledge_graph
pip install -e .

# Option D: zero-install from source (replace `brain-graph` with the command below)
PYTHONPATH=/path/to/knowledge_graph/src python3 -m brain_graph_mcp --help
```

Smoke-test your install in 30 seconds with the bundled synthetic workspace:

```bash
brain-graph demo
```

---

## 3. Set Up Your Workspace

Assume your code and notes live under `/path/to/your/projects`:

### Step 1 — Extract the Graphify knowledge graph

Run Graphify at your workspace root so it creates `graphify-out/graph.json` (and optionally `.graphify_labels.json` and `manifest.json`):

```bash
cd /path/to/your/projects
graphify .
```

### Step 2 — Initialize `brain-graph.json`

Generate a clean workspace config and auto-detect any Obsidian vault (`.obsidian/`):

```bash
brain-graph init --workspace /path/to/your/projects --owner "Your Name"
```

Useful flags:
- `--vault /path/to/vault` — set your Obsidian vault explicitly if it lives outside the workspace root (or if you have multiple vaults).
- `--force` — overwrite an existing `brain-graph.json`.

### Step 3 — Compile the SQLite + FTS5 database

```bash
brain-graph build --workspace /path/to/your/projects
```

This atomically compiles `graphify-out/graph.json` into `graphify-out/brain_graph.db` (`0o600` permissions) with camelCase/snake_case FTS5 indexes, views, and grounded facts.

### Step 4 — Connect your MCP client

Preview the config change first with `--dry-run`, then install:

```bash
# Preview without writing
brain-graph install --client claude --workspace /path/to/your/projects --dry-run

# Install (creates a timestamped .bak backup before merging)
brain-graph install --client antigravity --workspace /path/to/your/projects
# or: --client claude | claude-desktop | cursor
```

Supported client config paths:

| Client | `--client` value | Config file path |
| --- | --- | --- |
| Antigravity | `antigravity` | `~/.gemini/config/mcp_config.json` |
| Claude Code | `claude` | `~/.claude.json` |
| Claude Desktop (macOS) | `claude-desktop` | `~/Library/Application Support/Claude/claude_desktop_config.json` |
| Claude Desktop (Linux) | `claude-desktop` | `~/.config/Claude/claude_desktop_config.json` |
| Claude Desktop (Windows) | `claude-desktop` | `%APPDATA%/Claude/claude_desktop_config.json` |
| Cursor | `cursor` | `~/.cursor/mcp.json` |

Restart your client after installing so it picks up the new `brain-graph` MCP server.

#### Manual configuration (other MCP clients)

Add the following entry to your client's `mcpServers` map:

```json
{
  "mcpServers": {
    "brain-graph": {
      "command": "/path/to/python3",
      "args": [
        "-m",
        "brain_graph_mcp",
        "serve",
        "--workspace",
        "/path/to/your/projects"
      ]
    }
  }
}
```

### Step 5 — Verify your setup

```bash
brain-graph status --workspace /path/to/your/projects
```

Confirm that Python (`>= 3.10`), SQLite + FTS5, `graph.json`, `brain_graph.db` (`Stale: False`), and your Obsidian vault / `memories.md` path all report healthy.

---

## 4. Obsidian Two-Way Memory Workflow

`brain-graph-mcp` keeps persistent cross-session memories in a plain Markdown file (`memories.md`) mirrored into a shadow SQLite FTS5 index (`graphify-out/brain_memories.db`).

### Where `memories.md` lives

Resolution order (highest to lowest):
1. `--memories-md` CLI flag
2. `BRAIN_MEMORIES_MD` environment variable
3. `<obsidian_vault>/memories.md` when `obsidian_vault` is set in `brain-graph.json` or when a top-level `<workspace>/<dir>/.obsidian/` directory is auto-detected
4. `<workspace>/memories.md` fallback

### Working in Obsidian + AI Agents

- **Agent writes:** Ask your LLM to remember a durable convention, decision, or project note. It calls `brain_remember(content="...", category="decision", project="atlas-api")` (categories: `preference`, `fact`, `decision`, `goal`, `project_note`).
- **Human edits:** Open `memories.md` in Obsidian at any time. You can edit existing items, delete outdated lines, or add plain Markdown bullets under any `## Preferences`, `## Facts`, `## Decisions`, `## Goals`, or `## Project Notes` heading:

```markdown
## Decisions
- **Rate Limiting:** Prefer sliding-window rate limiting on public API gateways #backend
```

- **Automatic sync:** On every read, search, or write, `MemoryStore` checks `(mtime_ns, size, ino)` of `memories.md` and incrementally updates `brain_memories.db` with camelCase/snake_case FTS5 tokenization. No background daemon required.
- **Secret protection:** `brain_remember` automatically refuses API keys, GitHub/AWS/Slack tokens, JWTs, PEM private keys, and credentialed database URLs before writing to disk.

You can also manage memories from the terminal:

```bash
brain-graph memory remember "Use PostgreSQL advisory locks for job dedup" --category decision --project atlas-api
brain-graph memory list --workspace /path/to/your/projects
brain-graph memory search "advisory locks" --workspace /path/to/your/projects
```

---

## 5. Keeping Your Graph Fresh

When files in your workspace change, refresh Graphify and recompile the SQLite database:

```bash
cd /path/to/your/projects
graphify .
brain-graph build --workspace /path/to/your/projects
```

- `brain_about` and `brain-graph status` automatically compare `graph.json`'s mtime and SHA-256 against the DB metadata and warn when the compiled DB is stale (`stale: true`).
- `brain-graph build` swaps the new database in atomically via `os.replace()`, so running MCP clients pick up updates cleanly on the next query without needing a restart.

---

## 6. Customizing `brain-graph.json`

See [examples/brain-graph.example.json](../examples/brain-graph.example.json) for a full template. Key options:

- `owner`: `{ "name": "...", "aliases": [...], "node_ids": [...] }` — identifies your owner node for career and identity fact extraction.
- `obsidian_vault`: relative or absolute path to your Obsidian vault directory (or `null` for auto-detection).
- `project_status`: classify projects as `active`, `legacy_archive`, `superseded`, or `placeholder`.
- `project_aliases`: map shorthand aliases (`"atlas": "atlas-api"`) to canonical project folders.
- `project_categories`: group projects in `brain_about` and `brain_project`.
- `read_blocklist`: extra glob patterns blocked from `brain_read` on top of the built-in secret/key/DB blocklist.
- `exclude_paths`: directory names or relative path prefixes skipped when scanning workspace mtimes.
- `fact_rules`: fine-tune `career_relations`, `identity_relations`, `family_projects`, `exclude_risk_patterns`, and `exclude_career_source_patterns`.

> **Tip:** Keep `brain-graph.json`, `memories.md`, `graphify-out/`, and `*.db` out of public Git repos.

---

## 7. Troubleshooting

- **`brain-graph status` shows `Graph JSON: missing`:** Run `graphify .` in your workspace root first, or point `BRAIN_GRAPH_GRAPH` / `--graph` to an existing `graph.json`.
- **`SQLite DB: missing` or `Stale: True`:** Run `brain-graph build --workspace /path/to/your/projects`.
- **SQLite FTS5 unavailable:** Install a Python 3.10+ build compiled with SQLite FTS5 (official python.org, Homebrew, pyenv, or `uv python install` builds all include FTS5).
- **MCP client doesn't see `brain-graph` tools:** Verify the written config file from `brain-graph install` and restart the client app. You can test the stdio server directly with:
  ```bash
  brain-graph serve --workspace /path/to/your/projects --debug
  ```
- **Need to inspect queries directly without an LLM client?** Use the CLI query subcommands:
  ```bash
  brain-graph query about --workspace /path/to/your/projects
  brain-graph query search "rate limiter" --workspace /path/to/your/projects
  ```
