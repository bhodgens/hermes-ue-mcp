#!/usr/bin/env python3
"""
hermes-ue-mcp: a stdio MCP server that flattens the Unreal Engine MCP backend.

The UE MCP server (ModelContextProtocol plugin, port 8000) exposes only three
meta-tools: list_toolsets, describe_toolset, call_tool. Every real action must
be invoked through call_tool with a dotted toolset_name + tool_name, and a wrong
guess returns "Tool not found" — three of which trip Hermes's 60s circuit
breaker.

This proxy sits between Hermes and the UE backend and exposes:

  Tier 1 — curated flat tools (simplified schemas, 80% use case, no discovery):
    ue_status            — is the backend alive? what level is loaded?
    ue_find_actors       — search actors by name/type/tag (flat args)
    ue_get_properties    — read properties off a refPath (string, not object)
    ue_set_properties    — write properties (flat refpath + json values)

  Tier 2 — smart dispatch (uses the discovery index):
    ue_discover          — keyword-search all toolsets, return brief schemas
    ue_call              — resolve a short tool name, then dispatch

  Tier 3 — raw passthrough:
    ue_raw               — call any toolset.tool with raw args (escape hatch)

Design rule: curated tools (Tier 1) NEVER call discover(). They use their
hardcoded toolset paths directly, so they stay fast regardless of discovery
state. discover() iterates all toolsets via describe_toolset (slow), so it
only runs when ue_discover/ue_call explicitly need the index.

Connection lifecycle: each call opens a fresh streamable-http session to the
UE backend and closes it when done. This is required by anyio's same-task
cancel-scope semantics (FastMCP dispatches each tool to a fresh task). If the
backend is down, tools return a clear "backend unavailable" error — no crash,
no circuit-breaker trip on the Hermes side.

Usage (standalone, for testing):
    python3 server.py

Wired into Hermes via ~/.hermes/config.yaml:
    mcp_servers:
      ue:
        command: "<path-to-python-with-mcp-installed>"
        args: ["<path-to>/hermes-ue-mcp/server.py"]
        connect_timeout: 30

Environment variables:
    UE_MCP_URL        http://127.0.0.1:8000/mcp   backend URL
    UE_CONNECT_TIMEOUT  10                        connect timeout (seconds)
    UE_CALL_TIMEOUT     60                        per-call timeout (seconds)
    UE_BRIDGE_LOG       WARNING                   log level (DEBUG/INFO/WARNING)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from typing import Any

from mcp import types
from mcp.server.fastmcp import FastMCP

# mcp.client imports
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamablehttp_client

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

UE_MCP_URL = os.environ.get("UE_MCP_URL", "http://127.0.0.1:8000/mcp")
CONNECT_TIMEOUT = float(os.environ.get("UE_CONNECT_TIMEOUT", "10"))
CALL_TIMEOUT = float(os.environ.get("UE_CALL_TIMEOUT", "60"))

log = logging.getLogger("ue-bridge")

# ---------------------------------------------------------------------------
# Backend client (persistent session, lazy-connect, auto-reconnect)
# ---------------------------------------------------------------------------


class UeBackend:
    """Manages connections to the UE MCP backend.

    Opens a fresh streamable-http MCP client session for each call via async
    context managers that are entered AND exited in the SAME task. This is
    required by anyio's cancel-scope semantics: an async context manager
    that manages a task group (like streamablehttp_client) cannot be entered
    in one task and exited in another. FastMCP dispatches each tool call to
    a fresh task, so the tool function MUST own the full `async with` block.

    Connection overhead is ~1-2s per call (acceptable for a dev tool). The
    discovery index (toolset/tool name → full dotted path) is cached across
    calls and only rebuilt when discover() is explicitly invoked.
    """

    def __init__(self, url: str) -> None:
        self.url = url
        self._toolset_index: dict[str, str] = {}
        self._tool_index: dict[str, dict[str, Any]] = {}
        self._discovered = False

    async def call(
        self, toolset_name: str, tool_name: str, arguments: dict[str, Any]
    ) -> Any:
        """Dispatch a call_tool to the backend. Raises ConnectionError if down.

        Owns the full `async with` lifecycle for the backend connection in
        THIS task, satisfying anyio's same-task-scope requirement.
        """
        try:
            async with streamablehttp_client(self.url) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await asyncio.wait_for(
                        session.initialize(), timeout=CONNECT_TIMEOUT
                    )
                    result = await asyncio.wait_for(
                        session.call_tool(
                            "call_tool",
                            {
                                "toolset_name": toolset_name,
                                "tool_name": tool_name,
                                "arguments": arguments,
                            },
                        ),
                        timeout=CALL_TIMEOUT,
                    )
                    return self._extract_json(result)
        except ConnectionError:
            raise
        except Exception as exc:
            raise ConnectionError(
                f"UE MCP backend at {self.url} is unreachable: {exc}"
            ) from exc

    async def discover(self, force: bool = False) -> dict[str, Any]:
        """Populate the name-resolution index. Returns {toolsets, tools}.

        SLOW: iterates all toolsets via describe_toolset (~5 min for 68
        toolsets). Only call this from ue_discover/ue_call, never from the
        curated Tier 1 tools.
        """
        if self._discovered and not force:
            return {
                "toolsets": len(self._toolset_index),
                "tools": len(self._tool_index),
            }
        try:
            async with streamablehttp_client(self.url) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await asyncio.wait_for(
                        session.initialize(), timeout=CONNECT_TIMEOUT
                    )
                    ts_result = await asyncio.wait_for(
                        session.call_tool("list_toolsets", {}),
                        timeout=CALL_TIMEOUT,
                    )
                    toolsets_raw = self._extract_json(ts_result)
                    toolset_names: list[str] = []
                    if isinstance(toolsets_raw, str):
                        for line in toolsets_raw.splitlines():
                            line = line.strip().lstrip("- ").strip()
                            if line.startswith("ToolsetRegistry") or "." in line:
                                name = line.split(":")[0].strip()
                                if name and "." in name:
                                    toolset_names.append(name)
                    self._toolset_index.clear()
                    self._tool_index.clear()
                    for ts in toolset_names:
                        self._toolset_index[ts.split(".")[-1].lower()] = ts
                        try:
                            desc = await asyncio.wait_for(
                                session.call_tool(
                                    "describe_toolset", {"toolset_name": ts}
                                ),
                                timeout=CALL_TIMEOUT,
                            )
                            desc_json = self._extract_json(desc)
                            if isinstance(desc_json, dict):
                                for tool in desc_json.get("tools", []):
                                    full = tool.get("name", "")
                                    short = full.split(".")[-1]
                                    self._tool_index[short.lower()] = {
                                        "full": full,
                                        "toolset": ts,
                                        "description": tool.get("description", "")[:120],
                                    }
                        except Exception as exc:
                            log.warning("describe_toolset failed for %s: %s", ts, exc)
                    self._discovered = True
                    return {
                        "toolsets": len(self._toolset_index),
                        "tools": len(self._tool_index),
                    }
        except ConnectionError:
            raise
        except Exception as exc:
            raise ConnectionError(
                f"UE MCP backend at {self.url} is unreachable: {exc}"
            ) from exc

    def resolve_tool(self, query: str) -> list[dict[str, Any]]:
        """Fuzzy-resolve a short tool name to candidate full paths."""
        q = query.lower()
        exact = self._tool_index.get(q)
        if exact:
            return [exact]
        return [
            v for k, v in self._tool_index.items() if q in k
        ][:10]

    @staticmethod
    def _extract_json(result: Any) -> Any:
        for content in getattr(result, "content", []):
            if isinstance(content, types.TextContent):
                try:
                    return json.loads(content.text)
                except json.JSONDecodeError:
                    return content.text
        return None


backend = UeBackend(UE_MCP_URL)
mcp = FastMCP("ue-bridge")


# ---------------------------------------------------------------------------
# Tier 1: curated flat tools (fast path — no discovery, hardcoded toolsets)
# ---------------------------------------------------------------------------


@mcp.tool()
async def ue_status() -> str:
    """Check whether the UE MCP backend is alive and report the loaded level.

    Cheap liveness probe. Returns {backend_available, url, current_level}.
    Use this first in any UE task to confirm the editor is up and the proxy
    can reach it. Does NOT run discovery — always fast.
    """
    try:
        level = await backend.call(
            "editor_toolset.toolsets.scene.SceneTools",
            "get_current_level",
            {},
        )
        level_val = (
            level.get("returnValue") if isinstance(level, dict) else str(level)
        )
        return json.dumps(
            {
                "backend_available": True,
                "url": UE_MCP_URL,
                "current_level": level_val,
            },
            indent=2,
        )
    except ConnectionError as exc:
        return json.dumps(
            {"backend_available": False, "url": UE_MCP_URL, "error": str(exc)},
            indent=2,
        )


@mcp.tool()
async def ue_find_actors(
    name: str = "",
    tag: str = "",
    actor_type: str = "",
) -> str:
    """Find actors in the current level by name, tag, or type.

    Simplified wrapper over SceneTools.find_actors. All filters optional; pass
    an empty string to skip a filter. Returns a list of {refPath} handles.

    Args:
        name: Substring of actor label (case-insensitive). Empty = any.
        tag: Actor tag to match. Empty = any.
        actor_type: refPath of a class (e.g. "/Script/Engine.PointLight").
            Empty = any type.
    """
    args: dict[str, Any] = {
        "name": name,
        "tag": tag,
        "collision_channels": [],
    }
    if actor_type:
        args["actor_type"] = {"refPath": actor_type}
    try:
        result = await backend.call(
            "editor_toolset.toolsets.scene.SceneTools", "find_actors", args
        )
        return json.dumps(result, indent=2, default=str)
    except ConnectionError as exc:
        return json.dumps({"error": str(exc), "backend_available": False})


@mcp.tool()
async def ue_get_properties(
    object_path: str, properties: list[str] | None = None
) -> str:
    """Read properties from a UObject by refPath.

    Simplified wrapper over ObjectTools.get_properties. Takes a flat refPath
    string instead of {"refPath": "..."}.

    Args:
        object_path: refPath of the object (e.g. "/Game/Maps/Sandbox.Sandbox:PersistentLevel.PlayerStart").
        properties: Optional list of specific property names. Empty/None = all.
    """
    args: dict[str, Any] = {
        "instance": {"refPath": object_path},
        # The UE backend marks `properties` as required in its input schema.
        # An empty list means "all properties" (UE ObjectTools convention).
        # We always send it — omitting it causes a schema-validation error.
        "properties": properties if properties else [],
    }
    try:
        result = await backend.call(
            "editor_toolset.toolsets.object.ObjectTools",
            "get_properties",
            args,
        )
        return json.dumps(result, indent=2, default=str)
    except ConnectionError as exc:
        return json.dumps({"error": str(exc), "backend_available": False})


@mcp.tool()
async def ue_set_properties(object_path: str, values: str) -> str:
    """Set properties on a UObject by refPath.

    Simplified wrapper over ObjectTools.set_properties. Takes a flat refPath
    string and a JSON-string values blob (matching the backend's expectation
    that `values` is a JSON string, not an object).

    Args:
        object_path: refPath of the object.
        values: JSON string of the properties to set, e.g.
            '{"defaultValue": {"r": 0.5, "g": 0.2, "b": 0.1, "a": 1.0}}'
    """
    args = {"instance": {"refPath": object_path}, "values": values}
    try:
        result = await backend.call(
            "editor_toolset.toolsets.object.ObjectTools",
            "set_properties",
            args,
        )
        return json.dumps(result, indent=2, default=str)
    except ConnectionError as exc:
        return json.dumps({"error": str(exc), "backend_available": False})


# ---------------------------------------------------------------------------
# Tier 2: discovery + smart dispatch (uses the slow index)
# ---------------------------------------------------------------------------


@mcp.tool()
async def ue_discover(query: str = "") -> str:
    """Discover UE MCP toolsets and tools.

    With no query: builds the full name-resolution index (SLOW, ~5 min for 68
    toolsets — iterates describe_toolset on each) and returns a count.
    With a query: returns up to 10 tools whose short name contains the query.

    Run this once when you need to resolve short tool names via ue_call. The
    curated Tier 1 tools (ue_status, ue_find_actors, etc.) do NOT need this.

    Args:
        query: Optional substring to filter tools by short name.
    """
    try:
        await backend.discover()
    except ConnectionError as exc:
        return json.dumps({"error": str(exc), "backend_available": False})
    if query:
        matches = backend.resolve_tool(query)
        return json.dumps(
            {"matches": matches, "count": len(matches)}, indent=2
        )
    indexed = {
        "toolsets": len(backend._toolset_index),
        "tools": len(backend._tool_index),
        "toolset_shortcuts": sorted(backend._toolset_index.keys()),
    }
    return json.dumps(indexed, indent=2)


@mcp.tool()
async def ue_call(
    tool: str, arguments: dict[str, Any] | None = None
) -> str:
    """Call any UE MCP tool by short name, with auto-resolution.

    Resolves the short tool name (e.g. "list_folders", "find_actors") to its
    full dotted path via the discovery index. If the index is empty, runs
    discovery first (SLOW, ~5 min). If multiple tools share the short name,
    returns the candidates instead of guessing.

    This avoids the "Tool not found" error that trips Hermes's 60s circuit
    breaker when calling the UE backend's call_tool meta-tool directly with a
    wrong or partially-qualified name.

    For the common ops (find actors, get/set properties, run console), prefer
    the curated Tier 1 tools — they skip discovery entirely.

    Args:
        tool: Short tool name (e.g. "list_folders") or full dotted path.
        arguments: Arguments object matching the tool's input schema.
    """
    try:
        if "." in tool:
            # Fully-qualified: split last segment as tool, rest as toolset.
            parts = tool.rsplit(".", 1)
            result = await backend.call(parts[0], parts[1], arguments or {})
            return json.dumps(result, indent=2, default=str)
        # Short name: resolve via index.
        if not backend._discovered:
            await backend.discover()
        candidates = backend.resolve_tool(tool)
        if not candidates:
            return json.dumps(
                {"error": f"No tool matches '{tool}'. Run ue_discover to reindex."}
            )
        if len(candidates) > 1:
            return json.dumps(
                {
                    "ambiguous": tool,
                    "candidates": [
                        {"full": c["full"], "toolset": c["toolset"]}
                        for c in candidates
                    ],
                    "hint": "Call with the full dotted path to disambiguate.",
                },
                indent=2,
            )
        entry = candidates[0]
        result = await backend.call(
            entry["toolset"], entry["full"].split(".")[-1], arguments or {}
        )
        return json.dumps(result, indent=2, default=str)
    except ConnectionError as exc:
        return json.dumps({"error": str(exc), "backend_available": False})


@mcp.tool()
async def ue_raw(
    toolset: str, tool: str, arguments: dict[str, Any] | None = None
) -> str:
    """Call any UE MCP toolset.tool with raw arguments (escape hatch).

    Use when you know the exact dotted toolset path and tool name and want to
    bypass name resolution. The arguments must match the backend tool's
    inputSchema exactly (e.g. refPath as {"refPath": "..."}).

    Args:
        toolset: Full dotted toolset path (e.g. "editor_toolset.toolsets.scene.SceneTools").
        tool: Tool function name (e.g. "get_current_level").
        arguments: Raw arguments matching the backend schema.
    """
    try:
        result = await backend.call(toolset, tool, arguments or {})
        return json.dumps(result, indent=2, default=str)
    except ConnectionError as exc:
        return json.dumps({"error": str(exc), "backend_available": False})


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("UE_BRIDGE_LOG", "WARNING"),
        format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
        stream=sys.stderr,
    )
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
