# Demo: document writes

Use the copied fictional vault below, with no other writers. The CLI has no
document-read command; this demo reviews and hashes the same bytes in one
local read. In a real concurrent vault, a separately computed hash after
review is not evidence that the reviewed bytes were hashed. Prefer the
version from a reviewed MCP `get_document` response.

Run from the repository root with the locked workspace installed:

```sh
DEMO_DIR="$(mktemp -d)"
cp -R docs/demos/observatory/. "$DEMO_DIR/"
uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" init
uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" ingest --once
VERSION="$(python3 -c 'import hashlib,sys; b=open(sys.argv[1],"rb").read(); sys.stderr.buffer.write(b); print(hashlib.sha256(b).hexdigest())' "$DEMO_DIR/vault/comet.md")"
printf 'category: revised\n' | uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" put-document-metadata comet.md --expected-version "$VERSION" --format yaml --file -
uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" ingest --once
if printf 'old token' | uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" put-document-body comet.md --expected-version "$VERSION" --file -; then
  echo "unexpected success" >&2
  exit 1
fi
VERSION="$(python3 -c 'import hashlib,sys; b=open(sys.argv[1],"rb").read(); sys.stderr.buffer.write(b); print(hashlib.sha256(b).hexdigest())' "$DEMO_DIR/vault/comet.md")"
printf '%s\n' '---' 'category: body-update' '---' '# Updated comet' | uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" put-document-body comet.md --expected-version "$VERSION" --file -
printf '%s\n' '---' 'literal horizontal rule' | uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" put-document-body literal.md --create --literal --file -
uv run --offline --locked --all-packages matlock --config "$DEMO_DIR/matlock.toml" history --source cli
```

The stale-token write fails without changing the note. Re-read and review
before retrying as shown. The next write patches metadata from its embedded
frontmatter, and the final create retains its leading `---` in the body.
History lists three CLI writes. Publication precedes index catch-up; re-run
ingest and any required scans before expecting reads or search to reflect a
write. Metadata patches can reserialize frontmatter.

The following in-process simulation uses a synthetic vault, a deliberately
simulated principal, and no server or network. It obtains versions from
`get_document`, handles a stale-version conflict by re-ingesting and reviewing
again, and exercises both tools including literal mode:

```sh
uv run --offline --locked --all-packages python docs/demos/document_writes_mcp.py
```

This simulation bypasses authentication middleware and is not deployment
guidance. See the [MCP reference](../packages/matlock-mcp.md#document-writes)
and [CLI reference](../cli.md).
