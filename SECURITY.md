# Security Policy

## Supported Versions

| Version | Supported |
| --- | --- |
| `0.1.x` | Yes |

## Security Model & Built-in Defenses

`brain-graph-mcp` is designed to expose a local multi-project knowledge graph to LLM clients over stdio with defense in depth:

- **Local-only transport:** The MCP server communicates exclusively over stdin/stdout (JSON-RPC 2.0). It opens no network ports, makes no outbound HTTP requests, and collects no telemetry.
- **Read-only SQLite execution (`brain_sql`):**
  - Opens `brain_graph.db` with URI `mode=ro`, `PRAGMA query_only = ON`, and `PRAGMA busy_timeout = 2000`.
  - Allows only single `SELECT`, `WITH`, or `EXPLAIN` statements.
  - Rejects DML/DDL, `PRAGMA` statements, `pragma_*` table-valued functions, and stacked `;` statements.
  - Registers `conn.set_progress_handler()` (default `2.0s` timeout) to abort runaway recursive CTEs or Cartesian joins.
- **Sandboxed workspace file reader (`brain_read`):**
  - Resolves symlinks with `Path.resolve()` and enforces `is_relative_to(workspace_root)` to prevent path traversal and symlink escapes.
  - Blocks sensitive files by default (`.env*`, `*.pem`, `*.key`, `*.p12`, `id_rsa*`, `*secret*`, `*credential*`, `token.json`, `*.db`, `*.sqlite*`), plus any user-supplied `read_blocklist` globs in `brain-graph.json`.
  - Rejects binary files (NUL-byte detection).
- **Memory secret guardrail (`brain_remember`):**
  - Scans content before touching disk and rejects common credential patterns: OpenAI/Anthropic/Stripe keys (`sk-...`), Google API keys (`AIza...`), GitHub tokens (`ghp_...`, `github_pat_...`), AWS access keys (`AKIA...`, `ASIA...`), Slack tokens (`xox...`), JWTs, PEM private key blocks, and database URLs with embedded passwords.
- **File permissions & atomic writes:**
  - Compiled SQLite databases (`brain_graph.db`, `brain_memories.db`) are built via temporary files, verified with `PRAGMA integrity_check`, assigned `0o600` permissions, and atomically swapped with `os.replace()`.
  - Memory updates acquire advisory `fcntl.flock` locks before writing.
- **Payload bounds & strict JSON:**
  - Tool and resource outputs are capped at `32,000` characters, returning valid JSON truncation envelopes when `format="json"`.
  - JSON serialization enforces `allow_nan=False` (strict RFC 8259).

## Self-Hosting Hygiene

- Keep `brain-graph.json`, `memories.md`, `graphify-out/`, `*.db`, and `*.sqlite*` out of public Git repositories (all are ignored by default in `.gitignore`).
- Add any workspace-specific sensitive paths (such as private notes or customer exports) to `read_blocklist` in `brain-graph.json`.
- Review `brain-graph install --client <name> --dry-run` before writing client configuration files.

## Reporting a Vulnerability

If you discover a security vulnerability (such as a SQL read-only bypass, symlink traversal in `brain_read`, or secret-guardrail bypass):

1. **Do not open a public GitHub issue** with exploit details.
2. Submit a private report via [GitHub Security Advisories](https://github.com/fnuvanch/knowledge_graph/security/advisories/new).
3. Include a clear description of the issue, affected version, reproduction steps, and suggested mitigation if available.

We aim to acknowledge reports within 72 hours and coordinate a fix and disclosure timeline with the reporter.
