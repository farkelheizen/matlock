# Demos

All sample notes in `observatory/` are fictional. Copy the fixture into a
temporary directory; never point a demo at your real vault. Install the locked
workspace first as described in the [quickstart](../quickstart.md).

| Demo | Audience and outcome | Requirements |
| --- | --- | --- |
| [Offline quickstart](../quickstart.md) | Local user: initialize, ingest, and find a note. | Installed dependencies; no runtime network or credentials. |
| [Freshness and search](freshness-and-search.md) | Local user: observe stale content hidden and restored after re-ingest. | Completed quickstart. |
| [Snapshot recovery](snapshot-recovery.md) | Local operator: list stored versions, diff, restore exact bytes, and verify index catch-up. | Installed dependencies; uses a copied fictional vault with no credentials. |
| [Document writes](document-writes.md) | Local user and developer: version-checked metadata and body writes over CLI and simulated MCP. | Installed dependencies; copied or temporary fictional vault, no credentials. |
| [Search modes](search-modes.md) | Local user: compare FTS and metadata filters. | Completed quickstart; optional vector modes are separate. |
| [Local MCP simulation](local-mcp-simulation.md) | Developer: inspect an in-process tool call and result. | Installed dependencies; simulated principal, no service. |
| [Local MCP and concurrent ingestion](local-mcp-concurrency.md) | Local operator: run an authenticated MCP server beside continuous indexing, with OIDC or bearer-only auth. | `kch`, `dsec`, `evar`, and an externally selected disposable local profile. |
| [Semantic search](semantic-search.md) | Developer: try optional model-backed search. | Embedding extra and model/tokenizer download or pre-existing caches. |
| [Gemini acceptance](gemini-cloudflare-oidc-acceptance.md) | Operator: validate a real remote deployment. | Gemini GUI, Cloudflare Tunnel, Google OAuth credentials and configured access. |

CI replays the offline quickstart, snapshot-recovery, and simulated workflows.
It does not exercise the real external integration or download a model.
