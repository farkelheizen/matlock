# Contributing

The repository is a uv workspace. Python >=3.11 and uv are required.

```sh
uv sync --locked --all-packages
uv run --locked --all-packages ruff check .
uv run --locked --all-packages mypy --strict packages/*/src packages/matlock-cli/tests
uv run --locked --all-packages pytest --import-mode=importlib
```

`--import-mode=importlib` avoids collisions between same-named package test
modules. The focused documentation smoke test is:

```sh
uv run --locked --all-packages pytest --import-mode=importlib tests/test_documentation_demos.py
```

Use an appropriately named task branch, make focused changes, preserve package
dependency boundaries, and add tests for behavior changed. The single
documentation owner coordinates reviews of examples, CLI/config reference,
security claims, and package pages when their corresponding behavior changes.
Keep examples fictional, runnable in temporary directories, and free of
credentials. Never commit private vaults, generated indexes, local plans,
personal paths, or deployment evidence. Add notable changes under Unreleased
in [CHANGELOG.md](CHANGELOG.md).

CI checks Python 3.11 and 3.14, lint, strict typing, tests, and all package
builds. External integrations and model downloads are not covered by the
offline demos; describe any unrun checks in your change.
