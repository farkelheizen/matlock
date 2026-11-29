# Releasing Matlock

Matlock's eleven distributions use a **single lockstep version**. The intended
first release is 3.0.0. Their internal dependencies are pinned to exactly that
version, including the embedding extra: every release must update and publish
all eleven distributions together. Changes after the 3.0.0 baseline go under
Unreleased and receive a coordinated new version for the next release. This
checkout's version does not itself imply that packages or a release have been
published.

## Preparation

1. Verify ownership and availability of all eleven names on the target PyPI
   account. Configure a pending/trusted publisher for each project, referencing
   this repository, `.github/workflows/release.yml`, and the `pypi` environment.
   The names must not be assumed reserved just because they were previously free.
2. Configure GitHub's `pypi` environment and appropriate protection/review
   rules before dispatching. Ensure Actions and OIDC permissions are permitted.
   The workflow is manual, not triggered automatically by a tag; environment
   approval is effective only if protection is configured.
3. Update all eleven manifest versions **and every internal exact requirement**
   to the same new version. Run `uv lock` and commit the resulting lockfile.
   Preserve public package names and the CLI entry point.
4. Review the changelog, document the release's user-visible changes, and
   replace its pending-release marker with the release date when releasing. Run
   the checks in [contributing](contributing.md). Verify the intended release
   commit has been reviewed and the release workflow is present on the default
   branch before attempting a manual dispatch.
5. Build into a fresh output directory and inspect it:

   ```sh
   uv build --all-packages --out-dir release-dist
   uv run --locked python scripts/check-release-artifacts.py release-dist
   ```

   Expect eleven wheels and eleven source archives. Verify the contents do not
   include private material, local plans, workspace settings, or credentials.
   Test the wheel installation/CLI in a clean environment with dependencies
   available; inspect package metadata, including internal pins.

## Publish

Create and push a reviewed `v<version>` tag, then manually dispatch the
**Release** workflow for that tag. It checks the tag against the manifest
version, runs validation, builds and checks the artifacts, then waits for the
`pypi` environment before using OIDC trusted publishing. It uploads models,
then infrastructure, vault, workers/MCP, and CLI; after all uploads succeed it
creates a GitHub release with the artifacts. Do not run it on an unreviewed
commit. No credentials should be committed or printed.

Publishing is **not atomic across eleven PyPI projects**. A partial failure may
leave some immutable files published and no GitHub release. Stop, compare
published filenames and hashes with the validated artifacts, and resolve the
remaining uploads deliberately; do not overwrite or blindly rerun conflicting
files. Afterward verify all package versions and dependency resolution from
PyPI in a fresh environment, and compare the tag, GitHub release, filenames,
and package metadata. Keep external acceptance status separate: a package
release is not proof of Gemini/Cloudflare/Google OIDC acceptance.
