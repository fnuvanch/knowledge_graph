"""brain-graph-mcp: Grounded Graphify SQLite/FTS5 knowledge graph, Obsidian memory store, and MCP server."""

from __future__ import annotations

__version__ = "0.1.0"

from .config import (
    BRAIN_GRAPH_CONFIG_SCHEMA,
    BrainGraphConfig,
    FactRulesConfig,
    OwnerConfig,
    default_config_dict,
    detect_obsidian_vault,
    init_workspace,
    resolve_config,
)

__all__ = [
    "__version__",
    "BRAIN_GRAPH_CONFIG_SCHEMA",
    "BrainGraphConfig",
    "FactRulesConfig",
    "OwnerConfig",
    "default_config_dict",
    "detect_obsidian_vault",
    "init_workspace",
    "resolve_config",
]
