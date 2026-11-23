# Demo: in-process MCP with simulated identity

**Audience/outcome:** A developer sees a real MCP tool invocation over an
in-process client and a fictional indexed vault. This is **not authentication,
a network server, a Google login, or deployment acceptance**.

After installing the locked workspace, from the repository root:

```sh
uv run --offline --locked --all-packages python docs/demos/simulated_mcp.py
```

The program creates and removes its own temporary vault and index. It registers
only `full_text_search`, supplies a deliberately fabricated principal directly
to the request context, and runs an in-process FastMCP client. It bypasses
authentication middleware deliberately; never copy that shortcut into a
deployment. The JSON has `total_count` 1 and
`results[0].source_file = "comet.md"`. Remaining fields, such as scores, are
not promised to be stable. CI checks the count and path.
