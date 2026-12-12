# RAGOps Enterprise MCP Server (`mcp_server/`)

A standalone, cloud-hostable **Model Context Protocol (MCP)** server built with the official Python MCP SDK (`MCPServer`).  
It exposes your RAGOps Knowledge Base, Prompt-Safety/PII Guardrails, Observability Traces, and Jira/Support Ticket Escalation as real MCP tools over:

- **`streamable-http`** (`http(s)://<host>:8080/mcp`) — Recommended for cloud hosting & remote clients
- **`sse`** (`http(s)://<host>:8080/sse`) — Legacy remote SSE clients
- **`stdio`** — Local desktop clients (Claude Desktop, Cursor)

---

## Exposed Tools & Resources

### Tools
1. `ask_company_kb(query, top_k, username, role, session_id)` — Grounded RAG query with citations & injection blocking
2. `list_company_documents()` — Document catalog & chunk inventory
3. `get_query_trace(trace_id)` — Latency waterfall & chunk provenance inspection
4. `get_cache_health()` — Redis semantic cache hit rates & cost savings
5. `scan_prompt_safety(text)` — Prompt-injection & PII detector + redactor
6. `create_support_ticket(title, description, priority, project_key)` — Real Jira Cloud REST integration (or local sandbox fallback)
7. `list_support_tickets(status)` — List open/closed escalation tickets

### Resources
- `ragops://health` — Live RAGOps backend + MCP status
- `ragops://catalog` — Live document catalog summary

---

## 1. Run Locally

```bash
# Terminal 1: Start RAGOps Backend (port 8000)
ragops serve --port 8000

# Terminal 2: Start Standalone Hosted MCP Server (port 8080)
cd mcp_server
pip install -r requirements.txt
python server.py --transport streamable-http --port 8080
```

Verify health:
```bash
curl http://localhost:8080/health
```

---

## 2. Host on Cloud (Render / Railway / Docker)

### Option A: Docker
```bash
cd mcp_server
docker build -t ragops-mcp:latest .
docker run -d -p 8080:8080 \
  -e RAGOPS_API_URL="https://your-ragops-api.onrender.com" \
  -e MCP_API_KEY="your-secret-bearer-token" \
  ragops-mcp:latest
```

### Option B: Render / Railway
1. Create a new **Web Service** pointing to the `mcp_server/` directory (or using `mcp_server/Dockerfile`).
2. Set Environment Variables:
   - `RAGOPS_API_URL`: Your hosted RAGOps backend URL (e.g. `https://ragops-api.onrender.com`)
   - `MCP_API_KEY`: Secret token for `Authorization: Bearer <token>`
   - `MCP_TRANSPORT`: `streamable-http`
   - *(Optional Jira)* `JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN`, `JIRA_PROJECT_KEY`
3. Your live remote MCP endpoint will be:
   `https://<your-mcp-service>.onrender.com/mcp`

---

## 3. Connect from Anywhere

### Cursor / VS Code / Remote MCP Clients (`mcp.json`)
```json
{
  "mcpServers": {
    "ragops-enterprise": {
      "url": "https://<your-mcp-service>.onrender.com/mcp",
      "headers": {
        "Authorization": "Bearer your-secret-bearer-token"
      }
    }
  }
}
```

### Claude Desktop (Local `stdio` mode)
```json
{
  "mcpServers": {
    "ragops-enterprise": {
      "command": "python",
      "args": ["D:/Projects/RAGOps/mcp_server/server.py", "--transport", "stdio"],
      "env": {
        "RAGOPS_API_URL": "http://127.0.0.1:8000"
      }
    }
  }
}
```
