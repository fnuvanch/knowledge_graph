"""Configuration resolution for brain-graph-mcp.

Precedence (highest to lowest):
1. Explicit CLI flags / function arguments
2. Environment variables:
   - BRAIN_GRAPH_WORKSPACE
   - BRAIN_GRAPH_DB
   - BRAIN_GRAPH_GRAPH
   - BRAIN_MEMORIES_MD
   - BRAIN_MEMORIES_DB
   - BRAIN_GRAPH_CONFIG
3. Optional ``brain-graph.json`` in the workspace root (or ``BRAIN_GRAPH_CONFIG``)
4. Workspace-derived defaults:
   - ``<workspace>/graphify-out/graph.json``
   - ``<workspace>/graphify-out/brain_graph.db``
   - ``<workspace>/graphify-out/brain_memories.db``
   - ``<obsidian_vault>/memories.md`` if an Obsidian vault is configured or
     auto-detected (a top-level directory containing ``.obsidian/``), else
     ``<workspace>/memories.md``

``brain-graph.json`` Schema (JSON-Schema-style specification)::

    {
      "type": "object",
      "additionalProperties": false,
      "properties": {
        "owner": {
          "type": "object",
          "properties": {
            "name": {"type": "string", "description": "Display name of workspace owner"},
            "aliases": {"type": "array", "items": {"type": "string"}},
            "node_ids": {"type": "array", "items": {"type": "string"}}
          }
        },
        "obsidian_vault": {
          "type": ["string", "null"],
          "description": "Relative path (from workspace) or absolute path to Obsidian vault directory"
        },
        "fact_rules": {
          "type": "object",
          "properties": {
            "career_relations": {"type": "array", "items": {"type": "string"}},
            "identity_relations": {"type": "array", "items": {"type": "string"}},
            "family_projects": {"type": "array", "items": {"type": "string"}},
            "exclude_risk_patterns": {"type": "array", "items": {"type": "string"}},
            "exclude_career_source_patterns": {"type": "array", "items": {"type": "string"}}
          }
        },
        "read_blocklist": {
          "type": "array",
          "items": {"type": "string"},
          "description": "Extra glob patterns blocked by brain_read"
        },
        "exclude_paths": {
          "type": "array",
          "items": {"type": "string"},
          "description": "Directory names or relative path prefixes excluded from mtime walks"
        },
        "project_status": {
          "type": "object",
          "additionalProperties": {
            "type": "string",
            "enum": ["active", "legacy_archive", "superseded", "placeholder"]
          }
        },
        "project_aliases": {
          "type": "object",
          "additionalProperties": {"type": "string"},
          "description": "Mapping of alias -> canonical project name"
        },
        "project_categories": {
          "type": "object",
          "additionalProperties": {"type": "string"},
          "description": "Optional mapping of project name -> category label"
        }
      }
    }
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

ENV_WORKSPACE = "BRAIN_GRAPH_WORKSPACE"
ENV_DB = "BRAIN_GRAPH_DB"
ENV_GRAPH = "BRAIN_GRAPH_GRAPH"
ENV_MEMORIES_MD = "BRAIN_MEMORIES_MD"
ENV_MEMORIES_DB = "BRAIN_MEMORIES_DB"
ENV_CONFIG = "BRAIN_GRAPH_CONFIG"

VALID_PROJECT_STATUSES = frozenset({
    "active",
    "legacy_archive",
    "superseded",
    "placeholder",
})

BRAIN_GRAPH_CONFIG_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "owner": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "aliases": {"type": "array", "items": {"type": "string"}},
                "node_ids": {"type": "array", "items": {"type": "string"}},
            },
        },
        "obsidian_vault": {"type": ["string", "null"]},
        "fact_rules": {
            "type": "object",
            "properties": {
                "career_relations": {"type": "array", "items": {"type": "string"}},
                "identity_relations": {"type": "array", "items": {"type": "string"}},
                "family_projects": {"type": "array", "items": {"type": "string"}},
                "exclude_risk_patterns": {"type": "array", "items": {"type": "string"}},
                "exclude_career_source_patterns": {"type": "array", "items": {"type": "string"}},
            },
        },
        "read_blocklist": {"type": "array", "items": {"type": "string"}},
        "exclude_paths": {"type": "array", "items": {"type": "string"}},
        "project_status": {
            "type": "object",
            "additionalProperties": {
                "type": "string",
                "enum": sorted(VALID_PROJECT_STATUSES),
            },
        },
        "project_aliases": {
            "type": "object",
            "additionalProperties": {"type": "string"},
        },
        "project_categories": {
            "type": "object",
            "additionalProperties": {"type": "string"},
        },
    },
}


@dataclass(frozen=True)
class OwnerConfig:
    """Owner identity and hub node configuration."""

    name: str = ""
    aliases: tuple[str, ...] = ()
    node_ids: tuple[str, ...] = ()

    @property
    def is_configured(self) -> bool:
        return bool(self.name.strip() or self.node_ids)


@dataclass(frozen=True)
class FactRulesConfig:
    """Rules controlling profile_facts extraction."""

    career_relations: tuple[str, ...] = ("held_role",)
    identity_relations: tuple[str, ...] = ("proficient_in", "built")
    family_projects: tuple[str, ...] = ()
    exclude_risk_patterns: tuple[str, ...] = ()
    exclude_career_source_patterns: tuple[str, ...] = ()


@dataclass(frozen=True)
class BrainGraphConfig:
    """Resolved runtime configuration for brain-graph-mcp."""

    workspace: Path
    graph_path: Path
    labels_path: Path
    manifest_path: Path
    db_path: Path
    memories_md: Path
    memories_db: Path
    config_path: Path | None = None
    obsidian_vault: Path | None = None
    obsidian_auto_detected: bool = False
    owner: OwnerConfig = field(default_factory=OwnerConfig)
    fact_rules: FactRulesConfig = field(default_factory=FactRulesConfig)
    read_blocklist: tuple[str, ...] = ()
    exclude_paths: tuple[str, ...] = ()
    project_status: dict[str, str] = field(default_factory=dict)
    project_aliases: dict[str, str] = field(default_factory=dict)
    project_categories: dict[str, str] = field(default_factory=dict)

    def to_hash_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of config rules for hashing."""
        return {
            "owner": asdict(self.owner),
            "fact_rules": asdict(self.fact_rules),
            "read_blocklist": list(self.read_blocklist),
            "exclude_paths": list(self.exclude_paths),
            "project_status": dict(sorted(self.project_status.items())),
            "project_aliases": dict(sorted(self.project_aliases.items())),
            "project_categories": dict(sorted(self.project_categories.items())),
        }

    def config_hash(self) -> str:
        """Return a deterministic SHA-256 hex digest of the resolved config rules."""
        payload = json.dumps(self.to_hash_dict(), sort_keys=True, ensure_ascii=True)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def detect_obsidian_vault(workspace: Path) -> Path | None:
    """Auto-detect a top-level directory in *workspace* containing ``.obsidian/``."""
    if not workspace.is_dir():
        return None
    try:
        entries = sorted(workspace.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return None
    for entry in entries:
        if entry.name.startswith("."):
            continue
        if entry.is_dir() and (entry / ".obsidian").is_dir():
            return entry
    return None


def _as_str_tuple(val: Any, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    if val is None:
        return default
    if isinstance(val, (list, tuple)):
        return tuple(str(x).strip() for x in val if str(x).strip())
    return default


def _as_str_dict(val: Any) -> dict[str, str]:
    if not isinstance(val, dict):
        return {}
    return {str(k).strip(): str(v).strip() for k, v in val.items() if str(k).strip() and str(v).strip()}


def _load_json_config(config_path: Path) -> dict[str, Any]:
    try:
        raw = config_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {}
        return data
    except (OSError, json.JSONDecodeError):
        return {}


def _resolve_path(raw: str | Path, base: Path) -> Path:
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = base / p
    return p.resolve()


def resolve_config(
    *,
    workspace: str | Path | None = None,
    db_path: str | Path | None = None,
    graph_path: str | Path | None = None,
    memories_md: str | Path | None = None,
    memories_db: str | Path | None = None,
    config_path: str | Path | None = None,
    env: dict[str, str] | None = None,
) -> BrainGraphConfig:
    """Resolve configuration using CLI > env > brain-graph.json > workspace defaults."""
    environ = os.environ if env is None else env

    # 1. Workspace root
    ws_raw = workspace or environ.get(ENV_WORKSPACE) or os.getcwd()
    ws_path = Path(ws_raw).expanduser().resolve()

    # 2. Optional brain-graph.json
    cfg_raw = config_path or environ.get(ENV_CONFIG)
    resolved_cfg_path: Path | None = None
    cfg_data: dict[str, Any] = {}
    if cfg_raw:
        candidate = _resolve_path(cfg_raw, ws_path)
        if candidate.is_file():
            resolved_cfg_path = candidate
            cfg_data = _load_json_config(candidate)
    else:
        default_cfg = ws_path / "brain-graph.json"
        if default_cfg.is_file():
            resolved_cfg_path = default_cfg
            cfg_data = _load_json_config(default_cfg)

    # 3. Graph & DB paths
    graphify_dir = ws_path / "graphify-out"
    g_raw = graph_path or environ.get(ENV_GRAPH)
    resolved_graph = _resolve_path(g_raw, ws_path) if g_raw else (graphify_dir / "graph.json").resolve()
    graph_parent = resolved_graph.parent

    labels_path = (graph_parent / ".graphify_labels.json").resolve()
    manifest_path = (graph_parent / "manifest.json").resolve()

    d_raw = db_path or environ.get(ENV_DB)
    resolved_db = _resolve_path(d_raw, ws_path) if d_raw else (graphify_dir / "brain_graph.db").resolve()

    # 4. Obsidian vault & memories paths
    obsidian_vault: Path | None = None
    obsidian_auto = False
    vault_cfg = cfg_data.get("obsidian_vault")
    if isinstance(vault_cfg, str) and vault_cfg.strip():
        candidate_vault = _resolve_path(vault_cfg.strip(), ws_path)
        obsidian_vault = candidate_vault
    else:
        detected = detect_obsidian_vault(ws_path)
        if detected is not None:
            obsidian_vault = detected.resolve()
            obsidian_auto = True

    md_raw = memories_md or environ.get(ENV_MEMORIES_MD)
    if md_raw:
        resolved_memories_md = _resolve_path(md_raw, ws_path)
    elif obsidian_vault is not None:
        resolved_memories_md = (obsidian_vault / "memories.md").resolve()
    else:
        resolved_memories_md = (ws_path / "memories.md").resolve()

    mdb_raw = memories_db or environ.get(ENV_MEMORIES_DB)
    resolved_memories_db = (
        _resolve_path(mdb_raw, ws_path) if mdb_raw else (graphify_dir / "brain_memories.db").resolve()
    )

    # 5. Owner & fact rules
    owner_raw = cfg_data.get("owner") if isinstance(cfg_data.get("owner"), dict) else {}
    owner = OwnerConfig(
        name=str(owner_raw.get("name") or "").strip(),
        aliases=_as_str_tuple(owner_raw.get("aliases")),
        node_ids=_as_str_tuple(owner_raw.get("node_ids")),
    )

    rules_raw = cfg_data.get("fact_rules") if isinstance(cfg_data.get("fact_rules"), dict) else {}
    fact_rules = FactRulesConfig(
        career_relations=_as_str_tuple(rules_raw.get("career_relations"), ("held_role",)),
        identity_relations=_as_str_tuple(rules_raw.get("identity_relations"), ("proficient_in", "built")),
        family_projects=_as_str_tuple(rules_raw.get("family_projects")),
        exclude_risk_patterns=_as_str_tuple(rules_raw.get("exclude_risk_patterns")),
        exclude_career_source_patterns=_as_str_tuple(rules_raw.get("exclude_career_source_patterns")),
    )

    raw_statuses = _as_str_dict(cfg_data.get("project_status"))
    project_status = {
        proj: st for proj, st in raw_statuses.items() if st in VALID_PROJECT_STATUSES
    }

    return BrainGraphConfig(
        workspace=ws_path,
        graph_path=resolved_graph,
        labels_path=labels_path,
        manifest_path=manifest_path,
        db_path=resolved_db,
        memories_md=resolved_memories_md,
        memories_db=resolved_memories_db,
        config_path=resolved_cfg_path,
        obsidian_vault=obsidian_vault,
        obsidian_auto_detected=obsidian_auto,
        owner=owner,
        fact_rules=fact_rules,
        read_blocklist=_as_str_tuple(cfg_data.get("read_blocklist")),
        exclude_paths=_as_str_tuple(cfg_data.get("exclude_paths")),
        project_status=project_status,
        project_aliases=_as_str_dict(cfg_data.get("project_aliases")),
        project_categories=_as_str_dict(cfg_data.get("project_categories")),
    )


def default_config_dict(
    *,
    owner_name: str | None = None,
    obsidian_vault: str | None = None,
) -> dict[str, Any]:
    """Build a clean, generic ``brain-graph.json`` document matching the schema."""
    return {
        "owner": {
            "name": (owner_name or "").strip(),
            "aliases": [],
            "node_ids": [],
        },
        "obsidian_vault": obsidian_vault,
        "fact_rules": {
            "career_relations": ["held_role"],
            "identity_relations": ["proficient_in", "built"],
            "family_projects": [],
            "exclude_risk_patterns": [],
            "exclude_career_source_patterns": [],
        },
        "read_blocklist": [],
        "exclude_paths": [],
        "project_status": {},
        "project_aliases": {},
        "project_categories": {},
    }


def _atomic_write_config_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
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
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def init_workspace(
    workspace: str | Path | None = None,
    *,
    owner_name: str | None = None,
    obsidian_vault: str | Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Initialize a clean ``brain-graph.json`` in *workspace*.

    Auto-detects any top-level Obsidian vault (directory containing ``.obsidian/``)
    when *obsidian_vault* is omitted. Refuses to overwrite an existing config unless
    *force* is True.
    """
    ws_path = Path(workspace or os.getcwd()).expanduser().resolve()
    if not ws_path.is_dir():
        raise FileNotFoundError(f"Workspace directory not found: {ws_path}")

    config_path = ws_path / "brain-graph.json"
    existed_before = config_path.exists()
    if existed_before and not force:
        raise FileExistsError(
            f"Config already exists at {config_path}. Pass --force to overwrite."
        )

    vault_config_val: str | None = None
    resolved_vault: Path | None = None
    obsidian_auto = False

    if obsidian_vault is not None and str(obsidian_vault).strip():
        resolved_vault = _resolve_path(str(obsidian_vault).strip(), ws_path)
        try:
            vault_config_val = resolved_vault.relative_to(ws_path).as_posix()
        except ValueError:
            vault_config_val = str(resolved_vault)
    else:
        detected = detect_obsidian_vault(ws_path)
        if detected is not None:
            resolved_vault = detected.resolve()
            obsidian_auto = True
            try:
                vault_config_val = resolved_vault.relative_to(ws_path).as_posix()
            except ValueError:
                vault_config_val = str(resolved_vault)

    owner_clean = (owner_name or "").strip()
    config_data = default_config_dict(
        owner_name=owner_clean,
        obsidian_vault=vault_config_val,
    )
    _atomic_write_config_json(config_path, config_data)

    graph_path = (ws_path / "graphify-out" / "graph.json").resolve()
    memories_md = (
        (resolved_vault / "memories.md").resolve()
        if resolved_vault is not None
        else (ws_path / "memories.md").resolve()
    )

    return {
        "workspace": str(ws_path),
        "config_path": str(config_path),
        "overwritten": existed_before,
        "owner": owner_clean or None,
        "obsidian_vault": str(resolved_vault) if resolved_vault else None,
        "obsidian_vault_config": vault_config_val,
        "obsidian_auto_detected": obsidian_auto,
        "graph_path": str(graph_path),
        "graph_exists": graph_path.is_file(),
        "memories_md": str(memories_md),
        "config": config_data,
    }
