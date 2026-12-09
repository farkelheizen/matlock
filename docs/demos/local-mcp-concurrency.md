# Local MCP and concurrent ingestion

**Outcome:** run Matlock's HTTP MCP server locally while its ingestion watcher
continuously indexes the selected demo vault.

## Requirements

- The locked Matlock workspace dependencies.
- `kch`, `dsec`, and `evar`, with the operator's existing local profile selected
  outside this repository.
- A disposable local profile that uses an isolated demo vault and index, enables
  the MCP server, and binds it only to loopback.
- Select an OIDC-enabled profile for one run and a bearer-only profile for the
  other. Required credentials and all profile values stay in the local
  configuration and secret workflow; this repository contains none of them.

Do not run the demo against a real vault, shared index, or the Bill2 deployment.
The runner does not create or modify configuration. It prints the selected
authentication mode and aggregate ingestion counts, but not profile paths,
network addresses, document paths, or credentials.

## Run

From the repository root, run the demo under the selected local profile:

```sh
uv run --locked --all-packages python docs/demos/local_mcp_concurrency.py
```

Run it once with OIDC enabled, then select the bearer-only profile externally
and run it again. The server and watcher are separate processes using the same
selected profile. The runner refuses non-loopback MCP binds and stops both
processes when interrupted. Make a change to a fictional note in the disposable
demo vault to observe ingestion progress while the MCP server is available.

If the profile cannot be loaded, inspect it privately with the normal Matlock
configuration check; do not copy its values into this repository.
