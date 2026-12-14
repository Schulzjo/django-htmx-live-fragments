"""The client libraries the extras install are MIT-licensed, at every version they allow.

`tests/licences.py` reads every release from PyPI in CI's package job; these tests check
its reading of the metadata, the versions it selects, and the versions locked here.
"""

from __future__ import annotations

from importlib.metadata import metadata
from typing import Any

import pytest

from tests import licences

PACKAGING = "acceptance.md#packaging-and-documentation"

MIT_TEXT = (
    "MIT License\n\nCopyright (c) 2024-present, someone\n\n"
    "Permission is hereby granted, free of charge, to any person obtaining a copy\n..."
)
MIT_CLASSIFIER = "License :: OSI Approved :: MIT License"


def _info(**fields: Any) -> dict[str, Any]:
    return {"license": None, "license_expression": None, "classifiers": [], **fields}


@pytest.mark.spec(PACKAGING)
@pytest.mark.parametrize(
    "info",
    [
        _info(license_expression="MIT"),
        _info(license="MIT"),
        _info(license="MIT License"),
        _info(license=MIT_TEXT),
        _info(classifiers=[MIT_CLASSIFIER, "Framework :: Django"]),
        _info(license_expression="MIT", license="", classifiers=[MIT_CLASSIFIER]),
    ],
)
def test_mit_metadata_is_mit(info: dict[str, Any]) -> None:
    assert licences.is_mit(info)


@pytest.mark.spec(PACKAGING)
@pytest.mark.parametrize(
    "info",
    [
        _info(),
        _info(license_expression="Apache-2.0"),
        _info(license_expression="MIT OR Apache-2.0"),
        _info(license="Apache License 2.0"),
        _info(license="MIT License\n\nAll rights reserved."),
        _info(classifiers=["License :: OSI Approved :: Apache Software License"]),
        _info(license_expression="MIT", classifiers=["License :: OSI Approved :: BSD License"]),
        _info(classifiers=[MIT_CLASSIFIER, "License :: Other/Proprietary License"]),
        _info(license="SSPL", classifiers=[MIT_CLASSIFIER]),
    ],
)
def test_other_or_missing_metadata_is_not_mit(info: dict[str, Any]) -> None:
    assert not licences.is_mit(info)


def _release(*, yanked: bool = False) -> list[dict[str, Any]]:
    return [{"yanked": yanked, "packagetype": "bdist_wheel"}]


@pytest.mark.spec(PACKAGING)
def test_the_allowed_versions_are_the_final_unyanked_releases_the_requirement_allows() -> None:
    releases = {
        "6.1.0": _release(),
        "6.2.0rc1": _release(),
        "6.2.0": _release(),
        "6.2.1": _release(yanked=True),
        "6.3.0": _release(),
        "7.0.0b1": _release(),
        "7.0": [],
    }

    assert licences.allowed_versions("valkey>=6.2", releases) == ["6.2.0", "6.3.0"]


@pytest.mark.spec(PACKAGING)
def test_the_allowed_versions_follow_the_specifier() -> None:
    releases = {"8.0.0": _release(), "8.1.0": _release(), "9.0.0": _release()}

    assert licences.allowed_versions("redis>=8.1,<9", releases) == ["8.1.0"]


@pytest.mark.spec(PACKAGING)
def test_the_extras_are_the_two_client_libraries() -> None:
    names = sorted(licences.requirement_name(requirement) for requirement in licences.extras())

    assert names == ["redis", "valkey"]


@pytest.mark.spec(PACKAGING)
@pytest.mark.parametrize("name", ["redis", "valkey"])
def test_the_locked_client_library_is_mit(name: str) -> None:
    found = metadata(name)
    info = {
        "license": found.get("License"),
        "license_expression": found.get("License-Expression"),
        "classifiers": found.get_all("Classifier") or [],
    }

    assert licences.is_mit(info)


def _pypi(projects: dict[str, dict[str, dict[str, Any]]]) -> Any:
    """A `_fetch` that answers from `projects`: each project's versions, each one's `info`."""

    def fetch(path: str) -> dict[str, Any]:
        name, _, version = path.partition("/")
        if not version:
            return {"releases": {number: _release() for number in projects[name]}}
        return {"info": projects[name][version]}

    return fetch


MIT = _info(license_expression="MIT")
APACHE = _info(license_expression="Apache-2.0")


@pytest.mark.spec(PACKAGING)
@pytest.mark.parametrize(
    ("projects", "status"),
    [
        ({"a": {"1.0": MIT, "1.1": MIT}, "b": {"1.0": MIT}}, 0),
        ({"a": {"1.0": APACHE, "1.1": MIT}, "b": {"1.0": MIT}}, 1),
        ({"a": {"1.0": MIT, "1.1": APACHE}, "b": {"1.0": MIT}}, 1),
        ({"a": {"1.0": MIT}, "b": {"1.0": APACHE}}, 1),
        ({"a": {"1.0": APACHE}, "b": {"1.0": MIT}}, 1),
        ({"a": {"0.9": MIT}, "b": {"1.0": MIT}}, 1),
        ({"a": {"1.0": MIT}, "b": {"0.9": MIT}}, 1),
    ],
    ids=[
        "all-mit",
        "an-older-one-not",
        "the-newest-not",
        "the-second-library-not",
        "the-first-library-not",
        "none-allowed-first",
        "none-allowed-second",
    ],
)
def test_main_fails_unless_every_allowed_release_of_each_library_is_mit(
    monkeypatch: pytest.MonkeyPatch, projects: dict[str, dict[str, dict[str, Any]]], status: int
) -> None:
    monkeypatch.setattr(licences, "extras", lambda: ["a>=1.0", "b>=1.0"])
    monkeypatch.setattr(licences, "_fetch", _pypi(projects))

    assert licences.main() == status
