# Agent instructions

## Workspace and local context

- Work from `matlock.code-workspace`, including the `matlock3 source` and `matlock3 docs` folders. If the workspace or required folders cannot be verified or accessed, ask before proceeding.
- Consult relevant `matlock3 docs` for project design and planning. If required guidance is unavailable or conflicts, ask for clarification.
- Treat local requirements, plans, logs, workspace configuration, and side-loaded documentation as local-only. Do not copy their contents into source-controlled artifacts or add them to source control. Keep planning files and the workspace file ignored.
- Consult related workspace folders when relevant; ask before modifying another project or local documentation.

## Planning and design

- When a `planning-with-files` plan is active for the task, resolve it and use its planning files throughout the work; keep its status and next step current. Do not silently use a separate plan.
- For a complicated or otherwise nontrivial request, use an active, task-specific `planning-with-files` plan. If none exists, prompt the user to create one before proceeding. Keep planning artifacts out of source control.
- Prefer the simplest design that meets the requirements. Avoid speculative features and abstractions. Provide customization hooks at clear, justified extension boundaries.
- Respect package responsibilities and dependency direction. Reuse existing patterns; ask before adding dependencies or making breaking public-interface changes.

## Branches and commits

- Before creating a commit, work on a dedicated branch rather than the default branch, unless the user explicitly requests otherwise.
- Name branches `<type>/<short-kebab-case-description>`, using an appropriate prefix such as `feat/`, `fix/`, `docs/`, `refactor/`, `test/`, `chore/`, or `release/`. Issue IDs are optional.

## Implementation and verification

- Preserve unrelated work and make focused changes. Maintain released documentation in `docs/` when behavior changes, and update `docs/CHANGELOG.md` under Unreleased for notable changes.
- When adding, removing, or changing MCP tools, update `docs/packages/matlock-mcp-tools.md` to reflect the registered tools, signatures, descriptions, annotations, defaults, result shapes, availability, and relevant semantics.
- Preserve security and privacy boundaries, particularly authentication, authorization, filesystem access, and private content. Fail closed and test changes to those boundaries.
- Run focused tests and checks appropriate to each change; broaden validation when warranted. Report checks that could not be run.
- During autonomous work, create focused commits at coherent, verified milestones. Do not include unrelated or local-only changes.
