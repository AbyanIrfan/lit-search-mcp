# lit-search-mcp

[![CI](https://github.com/AbyanIrfan/lit-search-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/AbyanIrfan/lit-search-mcp/actions/workflows/ci.yml)

A [Model Context Protocol](https://modelcontextprotocol.io) (MCP) server that gives AI assistants two literature search tools, backed by Semantic Scholar and arXiv. It runs locally over stdio for development, or as an OAuth-protected HTTP service in a container for production.

I built it to practice taking an AI tool from prototype to production: tool schema design, automated testing, token-based authentication, containerization, CI/CD and cloud deployment. The search logic comes from the literature-search step of my [agentic QAOA pipeline](https://github.com/AbyanIrfan/agentic_qaoa_portfolio_optimization).

## Tools

| Tool | Source | Use it for |
|---|---|---|
| `search_papers` | Semantic Scholar Graph API | Published and indexed papers, with citation counts, venues and an optional `year_from` filter |
| `search_arxiv` | arXiv API | The newest preprints, or papers whose Semantic Scholar record is missing an arXiv link or abstract. Supports `newest_first` sorting. |

Both tools return compact records (title, authors, year or date, venue, arXiv ID, URL and a trimmed abstract) so results fit comfortably in a model's context.

## Architecture

```mermaid
flowchart LR
    C["MCP client<br/>(Claude Code, MCP Inspector)"] -- "1. sign in" --> A["Auth0<br/>(authorization server)"]
    A -- "2. signed JWT" --> C
    C -- "3. MCP request + Bearer token" --> S["lit-search-mcp<br/>(resource server)"]
    S -- "verify with public keys (JWKS)" --> A
    S --> SS["Semantic Scholar API"]
    S --> AX["arXiv API"]
```

The server is an OAuth 2.1 **resource server**: it verifies tokens and never issues them. Auth0 handles sign-in and token issuance.

## Security

- **JWT verification.** Every request to `/mcp` needs a bearer token. The verifier checks the RS256 signature against Auth0's published keys, plus the issuer, audience and expiry. Only RS256 is accepted, which blocks algorithm-swap attacks such as `alg: none` or HS256 forgeries.
- **Scoped access.** Tokens must carry the `search:papers` scope. A valid token without it gets a 403.
- **Fail closed.** Any verification error, including Auth0 being unreachable, rejects the request. The server refuses to start in HTTP mode without auth configured.
- **DNS-rebinding protection.** An explicit host allowlist (`ALLOWED_HOSTS`) stays on in production. A valid token sent to an unexpected host still gets a 421.
- **Input validation.** Result limits are clamped, `search_arxiv` rejects empty queries and tool errors return safe, readable messages without stack traces.
- **Safe XML parsing.** arXiv's Atom feed is parsed with `defusedxml`.
- **Secrets stay out of code and images.** API keys come from environment variables or a git-ignored `.env` file, `.dockerignore` keeps `.env` out of the image and in Azure the key lives in the Container Apps secret store.
- **Least-privilege container.** The image runs as a non-root user.
- **Prompt-injection screening.** Titles and abstracts from external APIs are stripped of invisible characters and screened against a short list of instruction-like phrases. A matching field is replaced with a placeholder and flagged with `title_flagged` or `abstract_flagged`, while the paper's URL and arXiv ID are kept so it stays identifiable. Other fields, such as author and venue names, are not screened. Both tools are read-only, so an injected instruction can't make the server take any action.

## Project structure

```
lit-search-mcp/
├── src/lit_search_mcp/
│   ├── server.py       # MCP tools, server setup, HTTP transport, health check
│   └── auth.py         # Auth0 JWT verifier
├── tests/
│   ├── test_server.py  # tool behavior with mocked HTTP
│   └── test_auth.py    # token verification, including attack cases
├── .github/workflows/ci.yml
├── Dockerfile
├── .dockerignore
├── .env.example
└── pyproject.toml
```

## Quickstart (local, stdio)

Requires Python 3.14 and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/AbyanIrfan/lit-search-mcp.git
cd lit-search-mcp
uv sync
cp .env.example .env   # then add your Semantic Scholar key (optional, but avoids rate limits)
```

Try the tools in the MCP Inspector:

```bash
uv run mcp dev src/lit_search_mcp/server.py
```

Or add the server to Claude Code:

```bash
claude mcp add lit-search -- uv run --directory /path/to/lit-search-mcp lit-search-mcp
```

## Running over HTTP with auth

Set the Auth0 values in `.env` (see [Configuration](#configuration)), then:

```bash
MCP_TRANSPORT=streamable-http uv run lit-search-mcp
```

| Endpoint | Purpose | Auth |
|---|---|---|
| `/mcp` | MCP endpoint | Bearer token with `search:papers` |
| `/.well-known/oauth-protected-resource/mcp` | Tells clients which authorization server to use (RFC 9728) | None |
| `/health` | Liveness check | None |

## Configuration

| Variable | Required | Example | Purpose |
|---|---|---|---|
| `S2_API_KEY` | No | | Semantic Scholar API key for higher rate limits |
| `MCP_TRANSPORT` | No | `stdio` (default) or `streamable-http` | Transport to serve |
| `AUTH0_DOMAIN` | For HTTP | `your-tenant.us.auth0.com` | Auth0 tenant (with or without `https://`) |
| `AUTH0_AUDIENCE` | For HTTP | `https://lit-search-mcp` | Auth0 API identifier; must match the token's `aud` |
| `RESOURCE_SERVER_URL` | For HTTP | `https://your-app.azurecontainerapps.io/mcp` | Public URL of the MCP endpoint |
| `ALLOWED_HOSTS` | For HTTP | `your-app.azurecontainerapps.io` | Comma-separated host allowlist (default `127.0.0.1,localhost`) |
| `HOST` / `PORT` | No | `0.0.0.0` / `8000` | Bind address (the container sets `0.0.0.0`) |
| `ENABLE_ARXIV` | No | true | Set to false to disable search_arxiv |

## Testing

```bash
uv run pytest --cov --cov-report=term-missing
```

30 tests run offline in a few seconds, using mocked HTTP (respx), with 91% line coverage. Guardrail tests check that injection phrases in titles and abstracts are withheld, including ones hidden with zero-width characters. Registration tests check which tools the server lists with `ENABLE_ARXIV` on and off. The search tests cover field mapping, input validation, retry with exponential backoff on 429 responses and readable error handling. The auth tests sign their own tokens with a throwaway RSA key and check that valid tokens pass while expired, wrong-audience, wrong-issuer, forged-signature, HS256-swapped and malformed tokens are rejected.

Linting uses ruff:

```bash
uv run ruff check .
```

## CI/CD

GitHub Actions runs on every push and pull request:

1. **Test:** installs locked dependencies, lints with ruff and runs pytest with an 85% coverage gate.
2. **Image:** builds the Docker image, starts the container and smoke-tests it (`/health` must answer and `/mcp` must return 401 without a token), then on `main` pushes it to GitHub Container Registry tagged with the commit SHA and `latest`.
3. **Deploy:** on `main`, signs in to Azure with OpenID Connect (no stored cloud credentials), deploys the image tagged with this commit's SHA to Azure Container Apps and waits until the live `/health` check passes.

Pull requests run every check but never publish an image.

## Observability

The server writes one JSON object per log line. Every tool call logs the tool, caller (Auth0 client ID), outcome (`ok`, `tool_error` or `unexpected_error`), result count, latency and a truncated query. Upstream retries are logged separately. In Azure, latency and errors per tool can be queried in Log Analytics:

```kusto
ContainerAppConsoleLogs_CL
| where ContainerAppName_s == "lit-search-mcp"
| extend e = parse_json(substring(Log_s, indexof(Log_s, "{")))
| where e.event == "tool_call"
| summarize calls = count(), errors = countif(tostring(e.outcome) != "ok"),
            p50_ms = percentile(toint(e.duration_ms), 50), p95_ms = percentile(toint(e.duration_ms), 95)
  by tool = tostring(e.tool)
```

## Evals

`evals/run_evals.py` checks retrieval quality against the live Semantic Scholar API. A fixed set of queries each expects a known key paper, scored with recall@5, recall@10 and mean reciprocal rank (MRR). Rate-limited queries are reported as errors, not misses. Evals run weekly and on demand in a separate GitHub Actions workflow, so an upstream outage never blocks a deploy.

| Metric | Latest |
|---|---|
| recall@5 | 1.0 |
| recall@10 | 1.0 |
| MRR | 0.9 |

The current set is 5 queries, a smoke test of search quality rather than a full benchmark.

## Container

The Dockerfile uses a two-stage build: uv installs locked, production-only dependencies in a builder stage, and the runtime stage copies only the finished virtual environment and runs as a non-root user.

```bash
docker run -p 8000:8000 --env-file .env -e ALLOWED_HOSTS=localhost ghcr.io/abyanirfan/lit-search-mcp:latest
```

## Deployment

The server deploys to **Azure Container Apps** with external HTTPS ingress, scale-to-zero and the Semantic Scholar key stored as a Container Apps secret. Azure terminates TLS at its ingress, and the server trusts the forwarded headers so its public URLs use `https://`.
search_arxiv is disabled in the Azure deployment (ENABLE_ARXIV=false). Testing from inside the container showed arXiv returns 429 Rate exceeded to Azure's shared outbound IP addresses, even on the first request. It stays enabled when running locally.

Live MCP endpoint: `https://lit-search-mcp.happymoss-01e1e9ce.eastus.azurecontainerapps.io/mcp`. It requires an Auth0 access token with the `search:papers` scope.

## Roadmap

- [x] Automated deploy to Azure from CI using OpenID Connect
- [x] Structured logging and per-tool latency metrics
- [x] Retrieval evals scored with recall@k and MRR
- [x] Prompt-injection screening of returned abstracts
- [ ] Expand the eval set to 15-20 queries
- [ ] Interactive browser sign-in for MCP clients through Auth0 dynamic client registration

## License

Copyright 2026 Abyan Khabir Irfan. Licensed under the Apache License 2.0.
