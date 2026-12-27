import asyncio
import functools
import json
import logging
import os
import re
import time
from datetime import UTC, datetime

import httpx
import uvicorn
from defusedxml import ElementTree as ET
from dotenv import load_dotenv
from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl
from starlette.requests import Request
from starlette.responses import JSONResponse

from lit_search_mcp.auth import Auth0TokenVerifier
from lit_search_mcp.guardrails import screen

logger = logging.getLogger("lit_search_mcp")


class JsonFormatter(logging.Formatter):
    """One JSON object per line, so Azure Log Analytics can query each field."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            **getattr(record, "fields", {}),
        }
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def configure_logging() -> None:
    handler = logging.StreamHandler()  # stderr, so stdio's JSON-RPC on stdout stays clean
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    for name in ("mcp", "httpx", "uvicorn", "uvicorn.error", "uvicorn.access"):
        lib_logger = logging.getLogger(name)
        lib_logger.handlers.clear()
        lib_logger.propagate = True


def instrumented(fn):
    """Log one structured event per tool call: tool, caller, outcome, result count, latency."""

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        start = time.perf_counter()
        outcome, count = "ok", None
        try:
            result = await fn(*args, **kwargs)
            count = len(result)
            return result
        except ToolError:
            outcome = "tool_error"
            raise
        except Exception:
            outcome = "unexpected_error"
            raise
        finally:
            token = get_access_token()
            logger.info("tool_call", extra={"fields": {
                "event": "tool_call",
                "tool": fn.__name__,
                "caller": token.client_id if token else "local",
                "outcome": outcome,
                "results": count,
                "duration_ms": round((time.perf_counter() - start) * 1000),
                "query": str(kwargs.get("query", args[0] if args else ""))[:100],
            }})

    return wrapper

def _title_fields(raw: str | None) -> dict:
    text, flagged = screen(raw or "", field="title")
    if flagged:
        logger.warning("title_flagged", extra={"fields": {"event": "title_flagged"}})
    return {"title": text, "title_flagged": flagged}

def _abstract_fields(raw: str | None) -> dict:
    text, flagged = screen(raw or "")
    if flagged:
        logger.warning("abstract_flagged", extra={"fields": {"event": "abstract_flagged"}})
    return {"abstract": text[:500], "abstract_flagged": flagged}

load_dotenv()

S2_URL = "https://api.semanticscholar.org/graph/v1/paper/search"
FIELDS = "title,year,authors,venue,citationCount,externalIds,abstract,url"
ARXIV_URL = "https://export.arxiv.org/api/query"
ATOM = {"a": "http://www.w3.org/2005/Atom"}
TIMEOUT = httpx.Timeout(25.0, connect=10.0)
HEADERS = {"User-Agent": "lit-search-mcp/0.1 (+https://github.com/AbyanIrfan/lit-search-mcp)"}
ARXIV_ENABLED = os.getenv("ENABLE_ARXIV", "true").lower() == "true"
def build_server() -> MCPServer:
    """Build the server, with Auth0 auth if it's configured."""
    domain = os.getenv("AUTH0_DOMAIN", "").removeprefix("https://").strip("/")
    if not domain:
        return MCPServer("lit-search")  # local stdio development
    return MCPServer(
        "lit-search",
        token_verifier=Auth0TokenVerifier(domain, os.environ["AUTH0_AUDIENCE"]),
        auth=AuthSettings(
            issuer_url=AnyHttpUrl(f"https://{domain}/"),
            resource_server_url=AnyHttpUrl(os.environ["RESOURCE_SERVER_URL"]),
            required_scopes=["search:papers"],
            validate_token_resource=False,  # Auth0 uses its own audience IDs; the verifier checks aud
        ),
    )


mcp = build_server()

@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> JSONResponse:
    """Liveness probe for Azure. Unauthenticated, so it returns nothing sensitive."""
    return JSONResponse({"status": "ok"})

async def _get_with_retry(
    client: httpx.AsyncClient,
    url: str,
    params: dict,
    headers: dict,
    retries: int = 3,
) -> httpx.Response:
    """GET with exponential backoff on 429 responses and transient network errors."""
    host = httpx.URL(url).host
    for attempt in range(retries):
        try:
            resp = await client.get(url, params=params, headers=headers)
        except httpx.TransportError as exc:  # timeouts, dropped connections, DNS failures
            if attempt == retries - 1:
                raise
            logger.warning("upstream_retry", extra={"fields": {
                "event": "upstream_retry", "host": host,
                "attempt": attempt + 1, "reason": type(exc).__name__,
            }})
            await asyncio.sleep(2 ** attempt)
            continue
        if resp.status_code != 429:
            return resp
        logger.warning("upstream_retry", extra={"fields": {
            "event": "upstream_retry", "host": host,
            "attempt": attempt + 1, "reason": "429",
        }})
        await asyncio.sleep(2 ** attempt)
    return resp

@mcp.tool()
@instrumented
async def search_papers(query: str, limit: int = 5, year_from: int | None = None) -> list[dict]:
    """Search Semantic Scholar for academic papers.

    Args:
        query: Keywords describing the topic, e.g. "QAOA portfolio optimization".
        limit: Number of papers to return (1 to 20).
        year_from: Only return papers published in or after this year.
    """
    limit = max(1, min(limit, 20))
    params = {"query": query, "limit": limit, "fields": FIELDS}
    if year_from:
        params["year"] = f"{year_from}-"
    headers = {}
    if key := os.getenv("S2_API_KEY"):
        headers["x-api-key"] = key

    
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, headers=HEADERS) as client:
            resp = await _get_with_retry(client, S2_URL, params, headers)
    except httpx.TransportError as exc:
        hint = " or use search_arxiv instead" if ARXIV_ENABLED else ""
        raise ToolError(
            f"Semantic Scholar could not be reached. Try again shortly{hint}."
        ) from exc

    if resp.status_code == 429:
        raise ToolError("Semantic Scholar rate limit reached. Try again in a few seconds.")
    if resp.status_code != 200:
        raise ToolError(f"Semantic Scholar returned HTTP {resp.status_code}.")
    data = resp.json().get("data", [])

    return [
        {
            **_title_fields(p.get("title")),
            "year": p.get("year"),
            "authors": [a["name"] for a in p.get("authors", [])][:5],
            "venue": p.get("venue"),
            "citations": p.get("citationCount"),
            "arxiv_id": (p.get("externalIds") or {}).get("ArXiv"),
            "url": p.get("url"),
            **_abstract_fields(p.get("abstract")),
        }
        for p in data
    ]

@instrumented
async def search_arxiv(query: str, limit: int = 5, newest_first: bool = False) -> list[dict]:
    """Search arXiv directly for preprints, including very recent ones.

    Use this for the newest work, or when Semantic Scholar is missing a paper's
    arXiv link or abstract.

    Args:
        query: Keywords, e.g. "warm-start QAOA XY mixer".
        limit: Number of papers to return (1 to 20).
        newest_first: Sort by submission date instead of relevance.
    """
    limit = max(1, min(limit, 20))
    words = query.split()
    if not words:
        raise ToolError("query must contain at least one word.")
    params = {
        "search_query": " AND ".join(f"all:{w}" for w in words),
        "max_results": limit,
        "sortBy": "submittedDate" if newest_first else "relevance",
        "sortOrder": "descending",
    }

    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, headers=HEADERS, follow_redirects=True) as client:
            resp = await _get_with_retry(client, ARXIV_URL, params, {})
    except httpx.TransportError as exc:
        raise ToolError(
            "arXiv did not respond in time."
            "Try again shortly, or use search_papers instead."
            ) from exc

    if resp.status_code != 200:
        raise ToolError(f"arXiv returned HTTP {resp.status_code}.")

    try:
        root = ET.fromstring(resp.text)
    except ET.ParseError as exc:
        raise ToolError("arXiv returned a response that could not be read.") from exc

    root = ET.fromstring(resp.text)
    papers = []
    for entry in root.findall("a:entry", ATOM):
        raw_id = entry.findtext("a:id", default="", namespaces=ATOM).rsplit("/abs/", 1)[-1]
        arxiv_id = re.sub(r"v\d+$", "", raw_id)
        papers.append({
            **_title_fields(entry.findtext("a:title", default="", namespaces=ATOM)),
            "published": entry.findtext("a:published", default="", namespaces=ATOM)[:10],
            "authors": [a.findtext("a:name", default="", namespaces=ATOM)
                        for a in entry.findall("a:author", ATOM)][:5],
            "arxiv_id": arxiv_id,
            "url": f"https://arxiv.org/abs/{arxiv_id}",
            **_abstract_fields(entry.findtext("a:summary", default="", namespaces=ATOM)),
        })
    return papers

if ARXIV_ENABLED:
    mcp.tool()(search_arxiv)

def main():
    configure_logging()
    transport = os.getenv("MCP_TRANSPORT", "stdio")
    if transport == "stdio":
        mcp.run()
        return
    if not os.getenv("AUTH0_DOMAIN"):
        raise SystemExit("Refusing to serve over HTTP without auth: set AUTH0_DOMAIN.")

    hosts = [h.strip() for h in os.getenv("ALLOWED_HOSTS", "127.0.0.1,localhost").split(",") if h.strip()]
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts + [f"{h}:*" for h in hosts],
        allowed_origins=[f"https://{h}" for h in hosts] + [f"http://{h}:*" for h in hosts],
    )
    app = mcp.streamable_http_app(transport_security=security)
    uvicorn.run(
        app,
        host=os.getenv("HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "8000")),
        proxy_headers=True,       # Azure ends HTTPS at its proxy and forwards plain HTTP
        forwarded_allow_ips="*",  # only Azure's proxy can reach the container
        log_config=None,
    )

if __name__ == "__main__":
    main()