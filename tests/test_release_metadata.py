from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = {
    "matlock-auth",
    "matlock-cli",
    "matlock-db",
    "matlock-fs",
    "matlock-history",
    "matlock-ingest",
    "matlock-mcp",
    "matlock-models",
    "matlock-scan",
    "matlock-text",
    "matlock-vault",
}


def test_workspace_versions_and_internal_requirements_are_lockstep() -> None:
    manifests = {}
    for path in (ROOT / "packages").glob("*/pyproject.toml"):
        with path.open("rb") as stream:
            project = tomllib.load(stream)["project"]
        manifests[project["name"]] = project

    assert set(manifests) == PACKAGES
    versions = {project["version"] for project in manifests.values()}
    assert len(versions) == 1
    version = versions.pop()

    with (ROOT / "uv.lock").open("rb") as stream:
        lock = tomllib.load(stream)
    locked = {
        package["name"]: package["version"]
        for package in lock["package"]
        if package["name"] in PACKAGES
    }
    assert locked == dict.fromkeys(PACKAGES, version)

    for project in manifests.values():
        requirements = list(project["dependencies"])
        for extra in project.get("optional-dependencies", {}).values():
            requirements.extend(extra)
        for requirement in requirements:
            match = re.fullmatch(r"(matlock-[a-z]+)(?:\[[^]]+\])?==(.+)", requirement)
            if requirement.startswith("matlock-"):
                assert match is not None, requirement
                assert match.group(1) in PACKAGES
                assert match.group(2) == version


def test_release_workflow_publishes_all_packages_in_dependency_order() -> None:
    workflow = (ROOT / ".github/workflows/release.yml").read_text()
    match = re.search(r"for package in ([\w ]+); do", workflow)
    assert match is not None
    packages = [name.replace("_", "-") for name in match.group(1).split()]
    assert len(packages) == len(PACKAGES)
    assert set(packages) == PACKAGES

    for package in packages:
        with (ROOT / "packages" / package / "pyproject.toml").open("rb") as stream:
            project = tomllib.load(stream)["project"]
        requirements = list(project["dependencies"])
        for extra in project.get("optional-dependencies", {}).values():
            requirements.extend(extra)
        for requirement in requirements:
            dependency = re.match(r"(matlock-[a-z]+)", requirement)
            if dependency:
                assert packages.index(dependency.group(1)) < packages.index(package)
