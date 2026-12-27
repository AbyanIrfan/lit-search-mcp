import asyncio
import os
import re

import httpx
import uvicorn
from defusedxml import ElementTree as ET
from dotenv import load_dotenv
from mcp.server import MCPServer
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl
from starlette.requests import Request
from starlette.responses import JSONResponse

from lit_search_mcp.auth import Auth0TokenVerifier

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
    for attempt in range(retries):
        try:
            resp = await client.get(url, params=params, headers=headers)
        except httpx.TransportError:  # timeouts, dropped connections, DNS failures
            if attempt == retries - 1:
                raise
            await asyncio.sleep(2 ** attempt)
            continue
        if resp.status_code != 429:
            return resp
        await asyncio.sleep(2 ** attempt)
    return resp

@mcp.tool()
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
            "title": p.get("title"),
            "year": p.get("year"),
            "authors": [a["name"] for a in p.get("authors", [])][:5],
            "venue": p.get("venue"),
            "citations": p.get("citationCount"),
            "arxiv_id": (p.get("externalIds") or {}).get("ArXiv"),
            "url": p.get("url"),
            "abstract": (p.get("abstract") or "")[:500],
        }
        for p in data
    ]

async def search_arxiv(query: str, limit: int = 5, newest_first: bool = False) -> list[dict]:
    """Search arXiv directly for preprints, including very recent ones.

    Use this for the newest work, or when Semantic Scholar is missing a paper's
    arXiv link or abstract.

    Args:
        query: Keywords, e.g. "warm-start QAOA XY mixer".
        limit: Number of papers to return (1 to 20).
        newest_first: Sort by submission date instead of relevance.
    """
    if ARXIV_ENABLED:
        mcp.tool()(search_arxiv)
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
            "title": " ".join(entry.findtext("a:title", default="", namespaces=ATOM).split()),
            "published": entry.findtext("a:published", default="", namespaces=ATOM)[:10],
            "authors": [a.findtext("a:name", default="", namespaces=ATOM)
                        for a in entry.findall("a:author", ATOM)][:5],
            "arxiv_id": arxiv_id,
            "url": f"https://arxiv.org/abs/{arxiv_id}",
            "abstract": " ".join(entry.findtext("a:summary", default="", namespaces=ATOM).split())[:500],
        })
    return papers

def main():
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
    )

if __name__ == "__main__":
    main()