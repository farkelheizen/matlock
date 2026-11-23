# Acceptance: Gemini GUI through Cloudflare Tunnel and Google OIDC

**Status: not yet run.** This is a real external acceptance procedure, not an
automated test or simulation. A local fake verifier or the
[in-process demo](local-mcp-simulation.md) cannot satisfy it.

## Prerequisites

- Access to a Gemini GUI that supports the target MCP connection and OAuth flow.
- An operational Cloudflare Tunnel and HTTPS hostname routed to the loopback
  Matlock server, with DNS/access settings appropriate for your deployment.
- Google OAuth client setup, permitted test account, secure secret injection,
  exact client redirect URI(s), and the remote config in the
  [deployment guide](../deployment/mcp-google-oidc-cloudflare.md).
- An isolated fictional vault/index; one permitted account and, if available, a
  separate disallowed account or equivalent safe negative test.

## Run and record

1. Initialize and ingest the fictional vault with a separate trusted-local
   config. Configure the remote server with the same vault root, index, and ID,
   an explicit public HTTPS origin, read/search ACLs, limited tools, and no
   trusted-local mode.
2. Start the server on loopback and the tunnel. Verify the tunnel points to the
   intended local origin; do not infer identity from forwarded headers.
3. Configure Gemini with the public `/mcp` endpoint. Complete the real Google
   login and consent flow as the permitted user. Record whether the client
   connects and discovers only the enabled tools.
4. Invoke an enabled search and document read against a known fictional note.
   Record the expected path/count and the observed result. Verify a missing or
   unauthorized document is not disclosed.
5. Test a disallowed account, invalid session, or revoked access when feasible.
   Record a denial; never capture bearer tokens, secrets, private URLs, or
   real document contents. If a negative test cannot be performed, record it as
   **not run**, not passed.
6. Record date, versions, client and tunnel configuration identifiers in a
   private operational log, plus sanitized pass/fail evidence and any skipped
   checks. Stop server/tunnel and revoke temporary credentials.

Mark end-to-end acceptance **passed only** when the real login, connection,
authorized tool call, and relevant denial checks have all passed. A partial run
is incomplete. Do not copy deployment-specific configuration or private
operational evidence into tracked documentation.
