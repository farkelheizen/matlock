# matlock-auth

Transport-neutral verified identity, role resolution, ACL evaluation, and
bounded caches. Import `OIDCConfig`, `OIDCVerifier`, `PrincipalResolver`,
`ACLRule`, and `AuthService` from `matlock_auth`. Authentication and policy
fail closed; the service does not provide transport middleware. Matlock
dependency: `matlock-models`.

The configured first-release MCP deployment uses Google; a general OIDC API
does not imply support for arbitrary provider deployments. See
[configuration](../configuration.md#acls-and-hooks).
