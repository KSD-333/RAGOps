"""Async MCP Client for connecting RAGOps to hosted remote MCP servers over Streamable HTTP."""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
from typing import Any

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from ragops.core.logging import get_logger

logger = get_logger(__name__)


def _build_headers(api_key: str | None = None) -> dict[str, str]:
    token = (api_key or os.getenv("MCP_API_KEY", "")).strip()
    if token:
        return {"Authorization": f"Bearer {token}"}
    return {}


async def list_remote_mcp_tools(
    server_url: str | None = None,
    api_key: str | None = None,
) -> list[dict[str, Any]]:
    """Connect to a hosted MCP server over Streamable HTTP and list available tools."""
    url = (server_url or os.getenv("MCP_SERVER_URL", "http://127.0.0.1:8080/mcp")).strip()
    headers = _build_headers(api_key)

    async with httpx.AsyncClient(headers=headers, timeout=15.0) as http_client:
        async with streamable_http_client(url, http_client=http_client) as streams:
            read_stream, write_stream = streams[0], streams[1]
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                result = await session.list_tools()
                return [
                    {
                        "name": t.name,
                        "description": t.description or "",
                        "input_schema": getattr(t, "input_schema", None) or getattr(t, "inputSchema", {}),
                    }
                    for t in result.tools
                ]


async def call_remote_mcp_tool(
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    server_url: str | None = None,
    api_key: str | None = None,
) -> dict[str, Any]:
    """Invoke a tool on a hosted MCP server over Streamable HTTP."""
    url = (server_url or os.getenv("MCP_SERVER_URL", "http://127.0.0.1:8080/mcp")).strip()
    headers = _build_headers(api_key)

    async with httpx.AsyncClient(headers=headers, timeout=30.0) as http_client:
        async with streamable_http_client(url, http_client=http_client) as streams:
            read_stream, write_stream = streams[0], streams[1]
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                result = await session.call_tool(tool_name, arguments=arguments or {})
                parsed_content: list[Any] = []
                for block in result.content:
                    text = getattr(block, "text", None)
                    if text is not None:
                        try:
                            parsed_content.append(json.loads(text))
                        except Exception:
                            parsed_content.append(text)
                    else:
                        parsed_content.append(str(block))
                return {
                    "tool": tool_name,
                    "is_error": bool(getattr(result, "is_error", getattr(result, "isError", False))),
                    "content": parsed_content[0] if len(parsed_content) == 1 else parsed_content,
                }


def call_remote_mcp_tool_sync(
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    server_url: str | None = None,
    api_key: str | None = None,
    timeout_sec: float = 8.0,
) -> dict[str, Any]:
    """Synchronous wrapper safe to call from both sync code and active FastAPI event loops."""
    coro = call_remote_mcp_tool(
        tool_name=tool_name,
        arguments=arguments,
        server_url=server_url,
        api_key=api_key,
    )
    try:
        asyncio.get_running_loop()
        # Inside an active event loop: run in a separate thread
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(asyncio.run, coro)
            return future.result(timeout=timeout_sec)
    except RuntimeError:
        return asyncio.run(asyncio.wait_for(coro, timeout=timeout_sec))
