"""Optional local MCP stdio server exposing EdgePulse's read-only tools."""

import json
import os
import re
from typing import Any
from urllib.parse import urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from edgepulse.model import NoRedirect


base = os.environ.get("EDGEPULSE_URL", "http://127.0.0.1:8765").rstrip("/")
parts = urlsplit(base)
if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username
        or parts.password or parts.path or parts.query or parts.fragment):
    raise ValueError("EDGEPULSE_URL must contain only the HTTP(S) origin for EdgePulse")

server = FastMCP("EdgePulse", instructions="Read diagnostic evidence from the configured EdgePulse instance.")
read_only = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
opener = build_opener(ProxyHandler({}), NoRedirect())


def get_json(path):
    request = Request(base + path, headers={"Accept": "application/json"})
    with opener.open(request, timeout=5) as response:
        payload = response.read(1024 * 1024 + 1)
    if len(payload) > 1024 * 1024:
        raise ValueError("EdgePulse response exceeds the configured limit")
    return json.loads(payload)


@server.tool(annotations=read_only, structured_output=True)
def list_gateway_nodes() -> dict[str, Any]:
    """List the five virtual gateways and their latest recorded states."""
    return get_json("/api/nodes")


@server.tool(annotations=read_only, structured_output=True)
def list_recent_diagnostics(limit: int = 10) -> dict[str, Any]:
    """List recent incidents from newest to oldest, up to 25 at a time."""
    if not 1 <= limit <= 25:
        raise ValueError("limit must be between 1 and 25")
    return get_json("/api/runs?" + urlencode({"limit": limit}))


@server.tool(annotations=read_only, structured_output=True)
def get_diagnostic(run_id: str) -> dict[str, Any]:
    """Read captured evidence, knowledge version snapshots, facts, hypotheses, trace and approval."""
    if not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise ValueError("run_id must be a 32-character lowercase hexadecimal value")
    return get_json("/api/runs/" + run_id)


@server.tool(annotations=read_only, structured_output=True)
def search_runbook(query: str) -> dict[str, Any]:
    """Search the curated fault handbook by code, document ID or phrase."""
    if not 1 <= len(query.strip()) <= 100:
        raise ValueError("query must contain between 1 and 100 characters")
    return get_json("/api/runbooks?" + urlencode({"q": query}))


@server.tool(annotations=read_only, structured_output=True)
def search_knowledge(query: str) -> dict[str, Any]:
    """Search versioned knowledge entries by identifier, code or phrase."""
    if not 1 <= len(query.strip()) <= 100:
        raise ValueError("query must contain between 1 and 100 characters")
    return get_json("/api/knowledge?" + urlencode({"q": query}))


@server.tool(annotations=read_only, structured_output=True)
def get_runtime_metrics() -> dict[str, Any]:
    """Read the ten most recent samples measured inside the EdgePulse runtime environment."""
    result = get_json("/api/telemetry/host")
    result["samples"] = result["samples"][-10:]
    return result


if __name__ == "__main__":
    server.run(transport="stdio")
