from __future__ import annotations

import argparse
import configparser
import email
import tarfile
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def internal_requirements(requirements: list[str]) -> set[str]:
    return {
        "".join(requirement.split(";", 1)[0].split())
        for requirement in requirements
        if requirement.lower().startswith("matlock-")
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    expected_files: set[str] = set()

    manifests = sorted((ROOT / "packages").glob("*/pyproject.toml"))
    if len(manifests) != 11:
        raise SystemExit("Expected exactly eleven package manifests")
    for manifest in manifests:
        with manifest.open("rb") as stream:
            project = tomllib.load(stream)["project"]
        name, version = project["name"], project["version"]
        requirements = list(project["dependencies"])
        for extra in project.get("optional-dependencies", {}).values():
            requirements.extend(extra)
        expected_requirements = internal_requirements(requirements)
        normalized = name.replace("-", "_")
        wheel = f"{normalized}-{version}-py3-none-any.whl"
        sdist = f"{normalized}-{version}.tar.gz"
        expected_files.update((wheel, sdist))
        with zipfile.ZipFile(args.directory / wheel) as archive:
            metadata = email.message_from_bytes(
                archive.read(f"{normalized}-{version}.dist-info/METADATA")
            )
            if metadata["Name"] != name or metadata["Version"] != version:
                raise SystemExit(f"Invalid wheel metadata for {name}")
            if (
                internal_requirements(metadata.get_all("Requires-Dist", []))
                != expected_requirements
            ):
                raise SystemExit(f"Invalid wheel internal dependencies for {name}")
            if name == "matlock-cli":
                entries = configparser.ConfigParser()
                entries.read_string(
                    archive.read(f"{normalized}-{version}.dist-info/entry_points.txt").decode()
                )
                if entries["console_scripts"]["matlock"] != "matlock_cli.cli:main":
                    raise SystemExit("Missing or incorrect matlock entry point")
        with tarfile.open(args.directory / sdist, "r:gz") as archive:
            member = archive.extractfile(f"{normalized}-{version}/PKG-INFO")
            if member is None:
                raise SystemExit(f"Missing source metadata for {name}")
            metadata = email.message_from_bytes(member.read())
            if metadata["Name"] != name or metadata["Version"] != version:
                raise SystemExit(f"Invalid source metadata for {name}")
            if (
                internal_requirements(metadata.get_all("Requires-Dist", []))
                != expected_requirements
            ):
                raise SystemExit(f"Invalid source internal dependencies for {name}")

    actual_files = {
        path.name
        for path in args.directory.iterdir()
        if path.is_file() and path.name != ".gitignore"
    }
    if actual_files != expected_files:
        raise SystemExit(
            f"Artifact mismatch: missing={sorted(expected_files - actual_files)}, "
            f"unexpected={sorted(actual_files - expected_files)}"
        )
    print(f"Verified {len(expected_files)} release artifacts")


if __name__ == "__main__":
    main()
