# Header extraction demo

This offline example uses a disposable vault and SQLite index. The bundled
extractor returns one typed record per Markdown heading. Run from the checkout:

```sh
demo="$(mktemp -d "${TMPDIR:-/tmp}/matlock-subdocs.XXXXXX")"
mkdir -p "$demo/vault"
cat > "$demo/matlock.toml" <<'TOML'
[vault]
root = "vault"
vault_id = "header-demo"
[database]
path = "index.sqlite3"
[auth]
trusted_local = true
[[ingest.extractors]]
hook = "matlock_ingest.header_parser_example:extract"
record_type = "matlock_ingest.header_parser_example:Header"
parser_id = "header-parser-example"
parser_version = "0.1.2"
table = "headers"
auto_create = true
TOML
printf '# Journey\n\n## Packing\n\n## Route\n' > "$demo/vault/note.md"
uv run --locked --all-packages matlock --config "$demo/matlock.toml" init
uv run --locked --all-packages matlock --config "$demo/matlock.toml" ingest --once
printf '# Journey\n\n## Route\n\n## Arrival\n' > "$demo/vault/note.md"
uv run --locked --all-packages matlock --config "$demo/matlock.toml" ingest --once
printf '# Journey\n\n## Packing\n\n## Route\n' > "$demo/vault/note.md"
uv run --locked --all-packages matlock --config "$demo/matlock.toml" ingest --once
uv run --locked --all-packages python - "$demo/index.sqlite3" <<'PY'
import json
import sqlite3
import sys

with sqlite3.connect(sys.argv[1]) as db:
    rows = db.execute("""
        SELECT h.header_text, h.parent_header_id, h.ord_pos
        FROM headers h JOIN sub_document_references r
          ON h.doc_sha256 = r.doc_sha256 AND h.parser_name = r.parser_name
         AND h.parser_version = r.parser_version
        WHERE r.source_path = 'note.md'
        ORDER BY h.ord_pos
    """).fetchall()
    versions = db.execute("SELECT COUNT(*) FROM sub_document_versions").fetchone()[0]
    print(json.dumps({"headings": [row[0] for row in rows], "versions": versions}))
PY
```

The final line reports three current headings and two cached versions. The
reverted content reuses its previous extraction. The temporary directory is
left in place for inspection; remove it when finished.
