"""Retrieval evals: does search_papers rank known key papers near the top?"""
import asyncio
import json
import sys
from pathlib import Path

from mcp.server.mcpserver.exceptions import ToolError

from lit_search_mcp.server import search_papers

CASES = json.loads((Path(__file__).parent / "queries.json").read_text())
THRESHOLD = 0.6  # minimum recall@10 to pass
async def run_case(query: str) -> list[dict] | None:
    """Run one query, waiting out a rate limit once before giving up."""
    for attempt in range(2):
        try:
            return await search_papers(query, limit=10)
        except ToolError:
            if attempt == 1:
                return None
            await asyncio.sleep(10)

async def main() -> int:
    rows = []
    for case in CASES:
        results = await run_case(case["query"])
        if results is None:
            rows.append({"query": case["query"], "rank": None, "error": True})
        else:
            titles = [(r["title"] or "").lower() for r in results]
            rank = next((i + 1 for i, t in enumerate(titles) if case["expect"] in t), None)
            rows.append({"query": case["query"], "rank": rank, "error": False})
        await asyncio.sleep(3)  

    n = len(rows)
    scores = {
        "recall@5": round(sum(1 for r in rows if r["rank"] and r["rank"] <= 5) / n, 2),
        "recall@10": round(sum(1 for r in rows if r["rank"]) / n, 2),
        "mrr": round(sum(1 / r["rank"] for r in rows if r["rank"]) / n, 3),
    }
    for r in rows:
        label = "ERR" if r["error"] else (r["rank"] or "-")
        print(f"rank {label:>3}  {r['query']}")
    print(json.dumps(scores))

    if any(r["error"] for r in rows):
        print("Eval incomplete: some queries were rate-limited. Rerun later.")
        return 1
    return 0 if scores["recall@10"] >= THRESHOLD else 1


sys.exit(asyncio.run(main()))