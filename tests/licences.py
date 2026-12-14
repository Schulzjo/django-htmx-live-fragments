"""Checks that every release of the client libraries the extras allow is MIT-licensed.

CI's package job runs it (`uv run --no-project --with packaging python tests/licences.py`):
for each requirement of `pyproject.toml`'s extras, it reads from PyPI every final release
that isn't yanked and satisfies the requirement, and fails unless each one's licence
metadata says MIT and nothing else (docs/spec/acceptance.md#packaging-and-documentation).
"""

from __future__ import annotations

import json
import sys
import tomllib
import urllib.request
from pathlib import Path
from typing import Any

from packaging.requirements import Requirement
from packaging.version import InvalidVersion
from packaging.version import Version

ROOT = Path(__file__).resolve().parent.parent
PYPI = "https://pypi.org/pypi"
MIT_CLASSIFIER = "License :: OSI Approved :: MIT License"
# A licence field that holds the whole text, as valkey's does, says MIT by its heading and grant.
MIT_HEADING = "MIT License"
MIT_GRANT = "Permission is hereby granted, free of charge"


def extras() -> list[str]:
    """Every requirement of every extra in `pyproject.toml`."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    return [requirement for group in project.get("optional-dependencies", {}).values() for requirement in group]


def requirement_name(requirement: str) -> str:
    return Requirement(requirement).name


def allowed_versions(requirement: str, releases: dict[str, list[dict[str, Any]]]) -> list[str]:
    """The final releases with a file that isn't yanked and that `requirement` allows, oldest first."""
    specifier = Requirement(requirement).specifier
    allowed: list[Version] = []
    for name, files in releases.items():
        try:
            version = Version(name)
        except InvalidVersion:
            continue
        if version.is_prerelease or not any(not file.get("yanked") for file in files):
            continue
        if specifier.contains(version, prereleases=False):
            allowed.append(version)
    return [str(version) for version in sorted(allowed)]


def is_mit(info: dict[str, Any]) -> bool:
    """Whether a release's licence metadata says MIT, in every field that says anything."""
    says: list[bool] = []
    expression = (info.get("license_expression") or "").strip()
    if expression:
        says.append(expression == "MIT")
    text = (info.get("license") or "").strip()
    if text:
        says.append(text in {"MIT", MIT_HEADING} or (text.startswith(MIT_HEADING + "\n") and MIT_GRANT in text))
    classifiers = [classifier for classifier in info.get("classifiers") or [] if classifier.startswith("License ::")]
    says += [classifier == MIT_CLASSIFIER for classifier in classifiers]
    return bool(says) and all(says)


def _fetch(path: str) -> dict[str, Any]:
    request = urllib.request.Request(f"{PYPI}/{path}/json", headers={"User-Agent": "licence-check"})  # noqa: S310
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
        found: dict[str, Any] = json.load(response)
    return found


def main() -> int:
    failed = False
    for requirement in extras():
        name = requirement_name(requirement)
        versions = allowed_versions(requirement, _fetch(name)["releases"])
        if not versions:
            print(f"{requirement}: no release on PyPI satisfies it")  # noqa: T201
            failed = True
        for version in versions:
            info = _fetch(f"{name}/{version}")["info"]
            mit = is_mit(info)
            failed = failed or not mit
            licence = info.get("license_expression") or (info.get("license") or "").split("\n", 1)[0]
            print(f"{name} {version}: {'MIT' if mit else 'NOT MIT'} ({licence or 'classifiers only'})")  # noqa: T201
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
