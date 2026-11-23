# matlock-scan

Asynchronous content-addressed evaluation of indexed document bodies and
chunks. Import `ScanEngine`, `ScannerConfig`, `SecretHeuristicScanner`,
`Auditor`, and `AttributeHook` from `matlock_scan`. Matlock dependencies:
models and db. The package does not traverse the vault or decide whether a
vault response is authorized.

Scanning is optional, limited, and not a general sensitivity guarantee. See
[security and privacy](../security-and-privacy.md#scanning-is-optional-and-limited).
