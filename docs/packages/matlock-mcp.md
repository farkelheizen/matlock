# matlock-mcp

MCP server composition, transport controls, and tool mappings around the vault.
Import `MCPServerConfig`, `MCPTransportConfig`, `create_server`,
`register_tools`, and `run_server` from `matlock_mcp`. Matlock dependencies:
models, auth, and vault. Google authentication and loopback HTTP transport are
configured by the adapter.

The [simulation](../demos/local-mcp-simulation.md) bypasses authentication on
purpose; use the [deployment guide](../deployment/mcp-google-oidc-cloudflare.md)
for real access.
