"""The release check stops a publish whose tag and versions don't match (#100)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import TYPE_CHECKING

import pytest


if TYPE_CHECKING:
    from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def check_release() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_release", ROOT / ".github/scripts/check_release.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _tree(root: Path, *, project: str = "1.2.3", init: str = "1.2.3", lock: str = "1.2.3") -> Path:
    (root / "src/demo").mkdir(parents=True)
    (root / "pyproject.toml").write_text(f'[project]\nname = "demo"\nversion = "{project}"\n')
    (root / "src/demo/__init__.py").write_text(f'"""Demo."""\n\n__version__ = "{init}"\n')
    (root / "uv.lock").write_text(
        f'[[package]]\nname = "other"\nversion = "9"\n\n[[package]]\nname = "demo"\nversion = "{lock}"\n'
    )
    return root


def test_this_repository_is_consistent(check_release: ModuleType) -> None:
    assert check_release.find_problems(ROOT) == []


def test_matching_tag_passes(check_release: ModuleType, tmp_path: Path) -> None:
    assert check_release.find_problems(_tree(tmp_path), "refs/tags/v1.2.3") == []


@pytest.mark.parametrize("ref", ["refs/tags/v1.2.4", "refs/tags/1.2.3", "refs/heads/main", "refs/heads/v1.2.3", ""])
def test_any_other_ref_is_refused(check_release: ModuleType, tmp_path: Path, ref: str) -> None:
    problems = check_release.find_problems(_tree(tmp_path), ref)
    assert len(problems) == 1
    assert "needs the tag v1.2.3" in problems[0]


@pytest.mark.parametrize(("part", "name"), [("init", "__init__.py"), ("lock", "uv.lock")])
def test_version_left_behind_is_refused(check_release: ModuleType, tmp_path: Path, part: str, name: str) -> None:
    problems = check_release.find_problems(_tree(tmp_path, **{part: "1.2.2"}), "refs/tags/v1.2.3")
    assert problems == [f"{name} says 1.2.2, but pyproject.toml says 1.2.3"]
