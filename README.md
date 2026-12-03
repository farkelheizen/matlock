# Matlock 3

Matlock indexes a Markdown vault and provides local search and an authenticated
MCP server. Markdown files remain authoritative; SQLite is a derived index.
The workspace contains ten Python distributions, with `matlock-cli` composing
the services and providing the `matlock` command.

Matlock requires Python 3.11 or newer. This checkout targets the coordinated
3.3.0 release; publication to PyPI is not implied by the version number.

## Get started

From a checkout, install [uv](https://docs.astral.sh/uv/) and run the following
for a full local install of all workspace packages and extras:

```sh
uv sync --locked --all-packages --all-extras
uv run --locked --all-packages matlock --help
```

Initial dependency installation can require network access. Follow the
[offline quickstart](docs/quickstart.md) for a fictional vault, or explore the
[demos](docs/demos/README.md). For deployment, read the
[security and privacy guide](docs/security-and-privacy.md) before the
[MCP deployment guide](docs/deployment/mcp-google-oidc-cloudflare.md).

Once the coordinated 3.3.0 release is available on PyPI, install the CLI and
its matching Matlock dependencies into a Python virtual environment with
`python -m pip install 'matlock-cli==3.3.0'`. Publication has not been verified.

## Documentation

- [Configuration](docs/configuration.md) and [CLI reference](docs/cli.md)
- [Architecture](docs/architecture.md) and [package references](docs/packages/README.md)
- [Troubleshooting](docs/troubleshooting.md)
- [Contributing](docs/contributing.md), [releasing](docs/releasing.md), and
  [changelog](docs/CHANGELOG.md)

Keyword indexing does not require an embedding model. Embeddings and external
deployment are optional; the real Gemini/Cloudflare/Google OIDC acceptance
check has not yet been run.
