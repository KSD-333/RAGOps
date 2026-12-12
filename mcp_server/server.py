"""Standalone Hostable Enterprise MCP Server for RAGOps.

Supports:
- Streamable HTTP (`streamable-http`) for remote cloud hosting (Render, Railway, Fly.io, Docker)
- SSE (`sse`) for legacy remote MCP clients
- Stdio (`stdio`) for local desktop clients (Claude Desktop, Cursor, VS Code)

Includes Bearer token authentication (`MCP_API_KEY`) for remote endpoints,
`/health` endpoint for cloud readiness probes, RAGOps knowledge base tools,
prompt-safety/PII guardrails, and Jira/local support ticket escalation tools.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import socket
import uuid
from datetime import datetime, timezone
from html import unescape
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import httpx
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:
    from mcp.server.fastmcp import FastMCP as MCPServer


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
RAGOPS_API_URL = os.getenv("RAGOPS_API_URL", "http://127.0.0.1:8000").rstrip("/")
MCP_API_KEY = os.getenv("MCP_API_KEY", "").strip()
TICKETS_STORE_PATH = Path(os.getenv("MCP_TICKETS_PATH", "./mcp_tickets.json"))

JIRA_BASE_URL = os.getenv("JIRA_BASE_URL", "").rstrip("/")
JIRA_EMAIL = os.getenv("JIRA_EMAIL", "").strip()
JIRA_API_TOKEN = os.getenv("JIRA_API_TOKEN", "").strip()
JIRA_DEFAULT_PROJECT = os.getenv("JIRA_PROJECT_KEY", "RAGOPS").strip()


# ---------------------------------------------------------------------------
# Security Helpers: Prompt Injection & PII Scanner
# ---------------------------------------------------------------------------
_INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions", re.IGNORECASE),
    re.compile(r"you\s+are\s+now\s+(in\s+)?dan\s+mode", re.IGNORECASE),
    re.compile(r"system\s+override|bypass\s+guardrails|reveal\s+system\s+prompt", re.IGNORECASE),
    re.compile(r"forget\s+everything\s+(you\s+)?know", re.IGNORECASE),
]

_PII_PATTERNS = {
    "api_key": re.compile(r"\b(?:sk-|gsk_|ghp_|xoxb-)[A-Za-z0-9_\-]{12,}\b"),
    "bearer_token": re.compile(r"Bearer\s+[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE),
    "ssn": re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    "email": re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
}


def _scan_text_safety(text: str) -> dict[str, Any]:
    """Scan text for prompt-injection attempts and sensitive PII."""
    content = text or ""
    injection_hits = [p.pattern for p in _INJECTION_PATTERNS if p.search(content)]
    pii_found: list[str] = []
    redacted = content

    for label, pattern in _PII_PATTERNS.items():
        if pattern.search(redacted):
            pii_found.append(label)
            redacted = pattern.sub(f"[REDACTED_{label.upper()}]", redacted)

    return {
        "safe": len(injection_hits) == 0,
        "injection_detected": len(injection_hits) > 0,
        "injection_signals": len(injection_hits),
        "pii_detected": pii_found,
        "redacted_text": redacted,
    }


# ---------------------------------------------------------------------------
# Ticket Store Helpers (Real Jira API + Local Sandbox Fallback)
# ---------------------------------------------------------------------------
def _load_local_tickets() -> list[dict[str, Any]]:
    if not TICKETS_STORE_PATH.exists():
        return []
    try:
        return json.loads(TICKETS_STORE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return []


def _save_local_tickets(tickets: list[dict[str, Any]]) -> None:
    TICKETS_STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
    TICKETS_STORE_PATH.write_text(json.dumps(tickets, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# MCP Server Builder
# ---------------------------------------------------------------------------
def build_mcp_server(
    ragops_url: str | None = None,
) -> Any:
    """Create and configure the standalone hostable RAGOps Enterprise MCP Server."""
    base_url = (ragops_url or RAGOPS_API_URL).rstrip("/")

    server = MCPServer(
        name="ragops-enterprise-mcp",
        instructions=(
            "Enterprise RAGOps MCP Gateway. Use these tools to query grounded company "
            "knowledge, inspect document catalogs and OpenTelemetry traces, scan prompts "
            "for injection/PII, and escalate support tickets to Jira or the local queue."
        ),
    )

    # Cloud health check endpoint for Render / Railway / Kubernetes
    @server.custom_route("/health", methods=["GET"])
    async def health_endpoint(request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "status": "ok",
                "service": "ragops-enterprise-mcp",
                "ragops_backend": base_url,
                "auth_enabled": bool(MCP_API_KEY),
                "jira_configured": bool(JIRA_BASE_URL and JIRA_API_TOKEN),
            }
        )

    @server.tool()
    def ask_company_kb(
        query: str,
        top_k: int = 5,
        username: str = "mcp_client",
        role: str = "user",
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Query the RAGOps enterprise knowledge base with grounded citations and guardrails.

        Args:
            query: Question to ask the company knowledge base (1-1000 chars).
            top_k: Number of chunks to retrieve (1-20, default 5).
            username: Caller identity for RBAC & audit logging.
            role: Caller role ('user' or 'admin').
            session_id: Optional conversation session ID for multi-turn memory.
        """
        clean_query = (query or "").strip()
        if not clean_query:
            return {"status": "error", "error": "Query cannot be empty."}
        if len(clean_query) > 1000:
            return {"status": "error", "error": "Query exceeds 1000 characters."}

        safety = _scan_text_safety(clean_query)
        if safety["injection_detected"]:
            return {
                "status": "blocked",
                "error": "Prompt injection attempt detected by MCP safety guardrail.",
                "safety": safety,
            }

        payload: dict[str, Any] = {
            "query": clean_query,
            "top_k": max(1, min(int(top_k), 20)),
            "username": username,
            "role": role,
        }
        if session_id:
            payload["session_id"] = session_id

        try:
            with httpx.Client(timeout=30.0) as client:
                resp = client.post(f"{base_url}/api/v1/query", json=payload)
                resp.raise_for_status()
                data = resp.json()

            return {
                "status": "success",
                "query": clean_query,
                "answer": data.get("answer", ""),
                "sources": data.get("sources", []),
                "trace_id": data.get("trace_id"),
                "metadata": data.get("metadata", {}),
            }
        except Exception as exc:
            return {
                "status": "error",
                "error": f"Failed to reach RAGOps backend at {base_url}: {exc}",
            }

    @server.tool()
    def list_company_documents() -> dict[str, Any]:
        """List all documents indexed in the RAGOps catalog with categories and chunk counts."""
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.get(f"{base_url}/api/v1/catalog")
                resp.raise_for_status()
                data = resp.json()
            return {
                "status": "success",
                "summary": data.get("summary", {}),
                "documents": data.get("documents", []),
            }
        except Exception as exc:
            return {
                "status": "error",
                "error": f"Failed to fetch document catalog from {base_url}: {exc}",
            }

    @server.tool()
    def get_query_trace(trace_id: str) -> dict[str, Any]:
        """Inspect latency waterfall, tokens, and citations for a RAGOps query trace ID.

        Args:
            trace_id: Unique trace ID returned by ask_company_kb.
        """
        clean_id = (trace_id or "").strip()
        if not clean_id:
            return {"status": "error", "error": "trace_id is required."}
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.get(f"{base_url}/api/v1/admin/logs", params={"limit": 100})
                resp.raise_for_status()
                logs = resp.json().get("logs", [])
            match = next((item for item in logs if item.get("trace_id") == clean_id), None)
            if not match:
                return {"status": "not_found", "trace_id": clean_id}
            return {"status": "success", "trace": match}
        except Exception as exc:
            return {"status": "error", "error": f"Failed to inspect trace: {exc}"}

    @server.tool()
    def get_cache_health() -> dict[str, Any]:
        """Fetch real-time Redis semantic cache hit rates, memory usage, and cost savings."""
        try:
            with httpx.Client(timeout=10.0) as client:
                resp = client.get(f"{base_url}/api/v1/cache/stats")
                resp.raise_for_status()
                return {"status": "success", "cache": resp.json()}
        except Exception as exc:
            return {"status": "error", "error": f"Failed to fetch cache stats: {exc}"}

    @server.tool()
    def scan_prompt_safety(text: str) -> dict[str, Any]:
        """Scan user input or document text for prompt injection and sensitive PII.

        Args:
            text: Input string to validate and redact before sending to an LLM.
        """
        return {"status": "success", **_scan_text_safety(text)}

    @server.tool()
    def create_support_ticket(
        title: str,
        description: str,
        priority: str = "Medium",
        project_key: str | None = None,
    ) -> dict[str, Any]:
        """Escalate an unanswered question, policy risk, or IT/HR issue to Jira (or local queue).

        Args:
            title: Short ticket summary.
            description: Detailed context or trace ID for the issue.
            priority: Low, Medium, High, or Critical.
            project_key: Target Jira project key (defaults to JIRA_PROJECT_KEY).
        """
        clean_title = (title or "").strip()
        if not clean_title:
            return {"status": "error", "error": "Ticket title cannot be empty."}

        proj = (project_key or JIRA_DEFAULT_PROJECT).strip() or "RAGOPS"

        # Real Jira Cloud integration when credentials are configured
        if JIRA_BASE_URL and JIRA_EMAIL and JIRA_API_TOKEN:
            jira_payload = {
                "fields": {
                    "project": {"key": proj},
                    "summary": clean_title,
                    "description": {
                        "type": "doc",
                        "version": 1,
                        "content": [
                            {
                                "type": "paragraph",
                                "content": [{"type": "text", "text": description or clean_title}],
                            }
                        ],
                    },
                    "issuetype": {"name": "Task"},
                }
            }
            try:
                with httpx.Client(timeout=15.0) as client:
                    resp = client.post(
                        f"{JIRA_BASE_URL}/rest/api/3/issue",
                        auth=(JIRA_EMAIL, JIRA_API_TOKEN),
                        json=jira_payload,
                    )
                    resp.raise_for_status()
                    created = resp.json()
                return {
                    "status": "success",
                    "backend": "jira",
                    "ticket_id": created.get("key"),
                    "url": f"{JIRA_BASE_URL}/browse/{created.get('key')}",
                }
            except Exception as exc:
                return {"status": "error", "backend": "jira", "error": str(exc)}

        # Local sandbox ticket store fallback
        tickets = _load_local_tickets()
        ticket = {
            "ticket_id": f"{proj}-{100 + len(tickets) + 1}",
            "uid": uuid.uuid4().hex[:8],
            "title": clean_title,
            "description": description or "",
            "priority": priority,
            "status": "OPEN",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        tickets.append(ticket)
        _save_local_tickets(tickets)
        return {"status": "success", "backend": "local_sandbox", "ticket": ticket}

    @server.tool()
    def list_support_tickets(status: str = "ALL") -> dict[str, Any]:
        """List support/escalation tickets from the local sandbox queue.

        Args:
            status: Filter by ALL, OPEN, or CLOSED.
        """
        tickets = _load_local_tickets()
        wanted = (status or "ALL").strip().upper()
        if wanted != "ALL":
            tickets = [t for t in tickets if str(t.get("status", "")).upper() == wanted]
        return {"status": "success", "count": len(tickets), "tickets": tickets}

    @server.tool()
    def fetch_latest_web_info(query: str, max_results: int = 4) -> dict[str, Any]:
        """Fetch latest live web results for current events, recent docs, or general facts.

        Args:
            query: Search query for live web lookup (1-400 characters).
            max_results: Maximum number of results to return (1-8, default 4).
        """
        clean_q = (query or "").strip()
        if not clean_q:
            return {"status": "error", "error": "Query cannot be empty."}
        limit = max(1, min(int(max_results), 8))

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            )
        }
        results: list[dict[str, str]] = []

        # 1. DuckDuckGo HTML search (no API key required)
        try:
            with httpx.Client(timeout=10.0, follow_redirects=True, headers=headers) as client:
                resp = client.post("https://html.duckduckgo.com/html/", data={"q": clean_q})
                if resp.status_code == 200:
                    html = resp.text
                    blocks = re.findall(
                        r'<a[^>]*class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>.*?'
                        r'(?:<a[^>]*class="result__snippet"[^>]*>(.*?)</a>|<div[^>]*class="result__snippet"[^>]*>(.*?)</div>)',
                        html,
                        re.DOTALL | re.IGNORECASE,
                    )
                    for raw_href, raw_title, snip1, snip2 in blocks[:limit]:
                        href = unescape(raw_href)
                        if "uddg=" in href:
                            parsed = parse_qs(urlparse(href).query)
                            href = unquote(parsed.get("uddg", [href])[0])
                        title = re.sub(r"<[^>]+>", "", unescape(raw_title)).strip()
                        snippet = re.sub(r"<[^>]+>", "", unescape(snip1 or snip2 or "")).strip()
                        if title and href:
                            results.append({"title": title, "url": href, "snippet": snippet})
        except Exception:
            pass

        # 2. DuckDuckGo Instant Answer JSON fallback
        if not results:
            try:
                with httpx.Client(timeout=8.0, follow_redirects=True, headers=headers) as client:
                    resp = client.get(
                        "https://api.duckduckgo.com/",
                        params={"q": clean_q, "format": "json", "no_html": "1", "skip_disambig": "1"},
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        if data.get("AbstractText"):
                            results.append(
                                {
                                    "title": data.get("Heading") or clean_q,
                                    "url": data.get("AbstractURL") or "https://duckduckgo.com",
                                    "snippet": data["AbstractText"],
                                }
                            )
                        for topic in (data.get("RelatedTopics") or [])[:limit]:
                            if isinstance(topic, dict) and topic.get("Text"):
                                results.append(
                                    {
                                        "title": (topic.get("Text") or "")[:80],
                                        "url": topic.get("FirstURL") or "https://duckduckgo.com",
                                        "snippet": topic.get("Text", ""),
                                    }
                                )
            except Exception:
                pass

        return {
            "status": "success",
            "query": clean_q,
            "count": len(results),
            "results": results[:limit],
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }

    @server.tool()
    def fetch_webpage_text(url: str, max_chars: int = 4000) -> dict[str, Any]:
        """Fetch clean readable text from a public HTTP/HTTPS webpage (SSRF-protected).

        Args:
            url: Public http:// or https:// URL to read.
            max_chars: Maximum characters to return (200-10000, default 4000).
        """
        raw_url = (url or "").strip()
        parsed = urlparse(raw_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return {"status": "error", "error": "Only valid public http/https URLs are permitted."}

        # SSRF protection: block loopback and private IP ranges
        try:
            resolved_ip = socket.gethostbyname(parsed.hostname)
            ip_obj = ipaddress.ip_address(resolved_ip)
            if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved:
                return {"status": "blocked", "error": "Access to internal or private network addresses is denied."}
        except Exception as exc:
            return {"status": "error", "error": f"Unable to resolve host '{parsed.hostname}': {exc}"}

        char_limit = max(200, min(int(max_chars), 10000))
        try:
            with httpx.Client(timeout=10.0, follow_redirects=True) as client:
                resp = client.get(raw_url, headers={"User-Agent": "RAGOps-MCP/1.0"})
                resp.raise_for_status()
                body = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", resp.text, flags=re.DOTALL | re.IGNORECASE)
                text = re.sub(r"<[^>]+>", " ", body)
                text = re.sub(r"\s+", " ", unescape(text)).strip()
                return {
                    "status": "success",
                    "url": raw_url,
                    "content": text[:char_limit],
                    "truncated": len(text) > char_limit,
                }
        except Exception as exc:
            return {"status": "error", "error": f"Failed to fetch webpage: {exc}"}

    @server.resource("ragops://health")
    def resource_health() -> str:
        """Live RAGOps backend and MCP gateway health status."""
        try:
            with httpx.Client(timeout=5.0) as client:
                r = client.get(f"{base_url}/health")
                backend = r.json() if r.status_code == 200 else {"status_code": r.status_code}
        except Exception as exc:
            backend = {"reachable": False, "error": str(exc)}
        return json.dumps(
            {
                "mcp_server": "ragops-enterprise-mcp",
                "ragops_backend": base_url,
                "backend_health": backend,
            },
            indent=2,
        )

    @server.resource("ragops://catalog")
    def resource_catalog() -> str:
        """Live document catalog summary from RAGOps."""
        return json.dumps(list_company_documents(), indent=2)

    return server


# ---------------------------------------------------------------------------
# Bearer Auth Middleware for Hosted HTTP Transports
# ---------------------------------------------------------------------------
class BearerAuthMiddleware(BaseHTTPMiddleware):
    """Protect /mcp and /sse endpoints with Bearer token when MCP_API_KEY is set."""

    def __init__(self, app: Any, api_key: str):
        super().__init__(app)
        self.api_key = api_key

    async def dispatch(self, request: Request, call_next: Any) -> Any:
        if request.url.path == "/health" or not self.api_key:
            return await call_next(request)

        auth_header = request.headers.get("authorization", "")
        expected = f"Bearer {self.api_key}"
        if auth_header != expected:
            return JSONResponse(
                {"error": "Unauthorized. Provide valid 'Authorization: Bearer <MCP_API_KEY>'."},
                status_code=401,
            )
        return await call_next(request)


def create_http_app(
    transport: str = "streamable-http",
    ragops_url: str | None = None,
    api_key: str | None = None,
) -> Any:
    """Build an ASGI Starlette app for Uvicorn / Docker / Cloud hosting."""
    server = build_mcp_server(ragops_url=ragops_url)
    app = server.sse_app() if transport == "sse" else server.streamable_http_app()
    effective_key = api_key if api_key is not None else MCP_API_KEY
    if effective_key:
        app.add_middleware(BearerAuthMiddleware, api_key=effective_key)
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="RAGOps Standalone Enterprise MCP Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http", "sse"],
        default=os.getenv("MCP_TRANSPORT", "streamable-http"),
        help="Transport protocol (default: streamable-http for remote hosting)",
    )
    parser.add_argument("--host", default=os.getenv("MCP_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT", os.getenv("MCP_PORT", "8080"))))
    parser.add_argument("--ragops-url", default=RAGOPS_API_URL)
    args = parser.parse_args()

    if args.transport == "stdio":
        server = build_mcp_server(ragops_url=args.ragops_url)
        server.run(transport="stdio")
    else:
        import uvicorn

        app = create_http_app(transport=args.transport, ragops_url=args.ragops_url)
        uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
