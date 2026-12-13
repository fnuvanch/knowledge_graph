# Changelog

All notable changes to `brain-graph-mcp` are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added
- `brain-graph init` command (`--workspace`, `--owner`, `--vault`, `--force`) to generate a clean workspace `brain-graph.json`, auto-detect any Obsidian vault, and print tailored next steps.
- `claude-desktop` client support in `brain-graph install --client claude-desktop` across macOS, Linux, and Windows config locations with safe JSON merge, timestamped `.bak` backups, and `--dry-run`.
- Enhanced `brain-graph status` diagnostics reporting Python (`>= 3.10`) compatibility, SQLite version and FTS5 availability, resolved `config_path`, `graph_path`, `db_path`, staleness, detected Obsidian vault, and `memories.md` status.
- Turnkey self-hosting documentation (`docs/SELF_HOSTING.md`), contributor guide (`CONTRIBUTING.md`), and security policy (`SECURITY.md`).

### Changed
- Tightened `.gitignore` defaults to ignore `brain-graph.json`, `memories.md`, `graphify-out/`, `*.db`, `*.sqlite*`, `.env*`, and build artifacts.

## [0.1.0] - 2026-12-04

### Added
- Zero-dependency (Python >= 3.10 stdlib-only) CLI and MCP stdio server (`brain-graph`) implementing MCP protocol `2025-06-18`.
- Atomic SQLite + FTS5 graph compiler (`build_graph_db`) from Graphify `graph.json`, `.graphify_labels.json`, and `manifest.json` with `0o600` permissions and camelCase/snake_case token expansion.
- Strictly read-only query engine (`BrainGraphDB`) with 2s `set_progress_handler` query timeout, `pragma_*` TVF blocking, sandboxed workspace file reads, and staleness detection.
- Obsidian-synced persistent memory layer (`MemoryStore`) bridging `memories.md` with a shadow FTS5 index, advisory `fcntl.flock` atomic writes, and secret/credential guardrails.
- 12 MCP tools (`brain_about`, `brain_search`, `brain_project`, `brain_neighbors`, `brain_path`, `brain_sql`, `brain_schema`, `brain_read`, `brain_recent`, `brain_remember`, `brain_forget`, `brain_memories`) and 4 Markdown resources (`brain://about`, `brain://schema`, `brain://risks`, `brain://memories`).
- Built-in `brain-graph demo` command backed by a synthetic multi-project fixture (`demo_graph.json`).
- Client installer (`brain-graph install --client antigravity|claude|cursor`) with backup, merge, and `--dry-run` support.
