"""Safe, non-clobbering MCP client config installer for brain-graph-mcp."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CLIENT_CONFIG_RELPATHS: dict[str, Path] = {
    "antigravity": Path(".gemini/config/mcp_config.json"),
    "claude": Path(".claude.json"),
    "cursor": Path(".cursor/mcp.json"),
}

VALID_CLIENTS: tuple[str, ...] = ("antigravity", "claude", "claude-desktop", "cursor")


def _claude_desktop_config_path(
    base_home: Path,
    *,
    platform: str | None = None,
    env: dict[str, str] | None = None,
    home_was_explicit: bool = False,
) -> Path:
    plat = (platform or sys.platform).lower()
    if plat == "darwin":
        return base_home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    if plat.startswith("win") or plat == "cygwin":
        appdata: str | None = None
        if env is not None:
            appdata = (env.get("APPDATA") or "").strip() or None
        elif not home_was_explicit:
            appdata = (os.environ.get("APPDATA") or "").strip() or None
        if appdata:
            return Path(appdata) / "Claude" / "claude_desktop_config.json"
        return base_home / "AppData" / "Roaming" / "Claude" / "claude_desktop_config.json"
    # Linux and other POSIX systems
    return base_home / ".config" / "Claude" / "claude_desktop_config.json"


def get_client_config_path(
    client: str,
    *,
    home: Path | None = None,
    platform: str | None = None,
    env: dict[str, str] | None = None,
) -> Path:
    """Return the target MCP config path for *client* under *home*."""
    key = client.strip().lower()
    if key not in VALID_CLIENTS:
        raise ValueError(
            f"Unsupported client {client!r}. Choose one of: {', '.join(VALID_CLIENTS)}"
        )
    base_home = Path(home).expanduser().resolve() if home is not None else Path.home().resolve()
    if key == "claude-desktop":
        return _claude_desktop_config_path(
            base_home,
            platform=platform,
            env=env,
            home_was_explicit=(home is not None),
        )
    return base_home / CLIENT_CONFIG_RELPATHS[key]


def build_server_entry(
    workspace: str | Path,
    *,
    python_executable: str | None = None,
) -> dict[str, Any]:
    """Build the stdio MCP server entry for ``brain-graph``."""
    ws_abs = str(Path(workspace).expanduser().resolve())
    py_exe = python_executable or sys.executable
    return {
        "command": py_exe,
        "args": ["-m", "brain_graph_mcp", "serve", "--workspace", ws_abs],
    }


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    existing_mode: int | None = None
    if path.exists():
        try:
            existing_mode = path.stat().st_mode & 0o777
        except OSError:
            existing_mode = None

    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
        delete=False,
    ) as tf:
        tmp_path = Path(tf.name)
        tf.write(content)
        tf.flush()
        os.fsync(tf.fileno())

    try:
        os.chmod(tmp_path, existing_mode if existing_mode is not None else 0o600)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def install_client(
    client: str,
    *,
    workspace: str | Path | None = None,
    dry_run: bool = False,
    home: Path | None = None,
    python_executable: str | None = None,
    platform: str | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Merge a ``brain-graph`` stdio entry into the client's MCP config.

    Never clobbers existing servers or top-level keys. Creates a timestamped
    backup ``<file>.bak-<timestamp>`` before modifying an existing file.
    """
    target_path = get_client_config_path(client, home=home, platform=platform, env=env)
    ws_path = Path(workspace or os.getcwd()).expanduser().resolve()

    existing: dict[str, Any] = {}
    if target_path.exists():
        raw = target_path.read_text(encoding="utf-8").strip()
        if raw:
            loaded = json.loads(raw)
            if not isinstance(loaded, dict):
                raise ValueError(
                    f"Existing config at {target_path} is not a JSON object."
                )
            existing = loaded

    merged = dict(existing)
    servers_raw = merged.get("mcpServers")
    if servers_raw is None:
        servers: dict[str, Any] = {}
    elif isinstance(servers_raw, dict):
        servers = dict(servers_raw)
    else:
        raise ValueError(
            f"Existing 'mcpServers' in {target_path} is not a JSON object."
        )

    entry = build_server_entry(ws_path, python_executable=python_executable)
    servers["brain-graph"] = entry
    merged["mcpServers"] = servers

    backup_path: Path | None = None
    if not dry_run:
        if target_path.exists():
            ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup_path = target_path.with_name(f"{target_path.name}.bak-{ts}")
            shutil.copy2(target_path, backup_path)
        _atomic_write_json(target_path, merged)

    return {
        "client": client.strip().lower(),
        "config_path": str(target_path),
        "backup_path": str(backup_path) if backup_path else None,
        "dry_run": dry_run,
        "workspace": str(ws_path),
        "entry": entry,
        "merged": merged,
    }
