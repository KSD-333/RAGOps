"""API routes for connecting RAGOps to external/hosted MCP servers."""

from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ragops.tools.mcp_client import call_remote_mcp_tool, list_remote_mcp_tools

router = APIRouter(prefix="/mcp", tags=["mcp"])


class MCPCallRequest(BaseModel):
    tool_name: str = Field(..., min_length=1, max_length=128)
    arguments: dict[str, Any] = Field(default_factory=dict)
    server_url: str | None = None


@router.get("/tools")
async def get_mcp_tools(server_url: str | None = None) -> dict[str, Any]:
    """Discover tools exposed by the configured hosted MCP server."""
    target = (server_url or os.getenv("MCP_SERVER_URL", "http://127.0.0.1:8080/mcp")).strip()
    try:
        tools = await list_remote_mcp_tools(server_url=target)
        return {"status": "connected", "server_url": target, "tools": tools}
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Unable to connect to hosted MCP server at '{target}': {exc}",
        )


@router.post("/call")
async def invoke_mcp_tool(req: MCPCallRequest) -> dict[str, Any]:
    """Invoke a tool on the configured hosted MCP server."""
    target = (req.server_url or os.getenv("MCP_SERVER_URL", "http://127.0.0.1:8080/mcp")).strip()
    try:
        result = await call_remote_mcp_tool(
            tool_name=req.tool_name,
            arguments=req.arguments,
            server_url=target,
        )
        return {"status": "ok", "server_url": target, **result}
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"MCP tool invocation failed for '{req.tool_name}': {exc}",
        )
