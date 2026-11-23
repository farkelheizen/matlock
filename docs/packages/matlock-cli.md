# matlock-cli

The composition root and `matlock` command. Public Python imports include
`main`, `load_config`, `AppConfig`, `build_services`, and `ServiceBundle`.
The CLI depends on the other nine distributions. `ServiceBundle` owns opened
resources; use it as a context manager or call `close`.

See [CLI](../cli.md), [configuration](../configuration.md), and
[quickstart](../quickstart.md).
