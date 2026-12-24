"""Check that the package version is consistent and, for a release, matches the tag.

Usage:
    python check_release.py                    # versions agree with each other
    python check_release.py refs/tags/v1.2.3   # and the ref is the tag for them

Only the standard library is used, so it runs before anything is installed.
"""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path


def find_versions(root: Path) -> dict[str, str | None]:
    """Return the package version stated in each file that has one."""
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    init = (root / "src" / project["name"] / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__ = "([^"]+)"$', init, re.MULTILINE)
    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    locked = [package.get("version") for package in lock["package"] if package["name"] == project["name"]]
    return {
        "pyproject.toml": project["version"],
        "__init__.py": match.group(1) if match else None,
        "uv.lock": locked[0] if len(locked) == 1 else None,
    }


def find_problems(root: Path, ref: str | None = None) -> list[str]:
    """Return what is wrong with releasing this tree from this Git ref."""
    versions = find_versions(root)
    version = versions["pyproject.toml"]
    problems = [
        f"{name} says {found}, but pyproject.toml says {version}"
        for name, found in versions.items()
        if found != version
    ]
    if ref is not None and ref != f"refs/tags/v{version}":
        problems.append(f"publishing version {version} needs the tag v{version}, but the ref is {ref}")
    return problems


def main(args: list[str]) -> int:
    """Print every problem and return a process exit code."""
    root = Path(__file__).resolve().parents[2]
    problems = find_problems(root, args[0] if args else None)
    for problem in problems:
        sys.stdout.write(f"::error::{problem}\n")
    if not problems:
        sys.stdout.write(f"Version {find_versions(root)['pyproject.toml']} is consistent\n")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
