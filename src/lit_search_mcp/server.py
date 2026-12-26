import asyncio
import os

import httpx
from dotenv import load_dotenv
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

load_dotenv()

S2_URL = "https://api.semanticscholar.org/graph/v1/paper/search"
FIELDS = "title,year,authors,venue,citationCount,externalIds,abstract,url"
mcp = MCPServer("lit-search")

async def _get_with_retry(client: httpx.AsyncClient, url: str, params: dict, headers: dict, retries: int = 3) -> httpx.Response:
    """GET with exponential backoff on 429 rate-limit responses."""
    for attempt in range(retries):
        resp = await client.get(url, params=params, headers=headers)
        if resp.status_code != 429:
            return resp
        await asyncio.sleep(2 ** attempt)  # wait 1s, 2s, 4s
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

    async with httpx.AsyncClient(timeout=15) as client:
        resp = await _get_with_retry(client, S2_URL, params, headers)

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

def main():
    mcp.run()

if __name__ == "__main__":
    main()