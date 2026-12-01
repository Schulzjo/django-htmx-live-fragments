"""The browser tier's axes: three engines, each on the oldest supported htmx and the newest 2.x."""

import hashlib
import re
from pathlib import Path

import pytest
from django.core.exceptions import ImproperlyConfigured

from tests import echarts
from tests import htmx

ROOT = Path(__file__).resolve().parent.parent
CI = ROOT / ".github" / "workflows" / "ci.yml"
INDEX = ROOT / "docs" / "spec" / "index.md"
STATIC = ROOT / "tests" / "project" / "testapp" / "static"


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


def _browser_job() -> str:
    """The text of `ci.yml`'s `browser` job, up to the next job."""
    match = re.search(r"^  browser:\n(.*?)(?=^  \S|\Z)", CI.read_text(encoding="utf-8"), re.MULTILINE | re.DOTALL)
    assert match, f"{CI} has no `browser` job"
    return match.group(1)


def _matrix_axis(job: str, axis: str) -> set[str]:
    match = re.search(rf"^\s+{axis}: \[(.*)\]$", job, re.MULTILINE)
    assert match, f"the browser job's matrix has no `{axis}` axis"
    return {item.strip().strip("\"'") for item in match.group(1).split(",")}


@pytest.mark.spec("acceptance.md#compatibility")
def test_the_browser_matrix_is_the_oldest_supported_htmx_and_the_newest() -> None:
    floor = re.search(r"htmx (\d+\.\d+\.\d+) and later 2\.x", INDEX.read_text(encoding="utf-8"))
    assert floor, "index.md names no oldest supported htmx"
    job = _browser_job()

    assert _matrix_axis(job, "browser") == {"chromium", "firefox", "webkit"}
    assert _matrix_axis(job, "htmx") == {floor.group(1), htmx.NEWEST}
    assert set(htmx.VERSIONS) == {floor.group(1), htmx.NEWEST}
    assert max(htmx.VERSIONS, key=_version) == htmx.NEWEST
    assert _version(htmx.NEWEST)[0] == 2  # noqa: PLR2004
    # Every cell of the two axes runs, each with its own engine and its own htmx.
    assert not re.search(r"^\s+(exclude|include):", job, re.MULTILINE)
    assert "playwright install --with-deps ${{ matrix.browser }}" in job
    assert re.search(r"pytest -m browser .*--browser \$\{\{ matrix\.browser \}\}", job)
    assert "LF_TEST_HTMX: ${{ matrix.htmx }}" in job


@pytest.mark.spec("acceptance.md#compatibility")
@pytest.mark.parametrize("version", ["2.0.4", "2.0.11"])
def test_the_vendored_htmx_is_the_npm_release(version: str) -> None:
    source = (STATIC / htmx.static_path(version)).read_bytes()

    assert hashlib.sha256(source).hexdigest() == htmx.VERSIONS[version]
    assert f"version: '{version}'".encode() in source


def test_the_vendored_response_targets_is_the_npm_release() -> None:
    source = (STATIC / htmx.RESPONSE_TARGETS).read_bytes()

    assert hashlib.sha256(source).hexdigest() == htmx.RESPONSE_TARGETS_SHA256


def test_the_vendored_echarts_is_the_npm_release() -> None:
    source = (STATIC / echarts.STATIC_PATH).read_bytes()

    assert hashlib.sha256(source).hexdigest() == echarts.SHA256
    assert f'version="{echarts.VERSION}"'.encode() in source


@pytest.mark.parametrize("version", ["2.0.4", "2.0.11"])
def test_htmx_is_the_version_named(monkeypatch: pytest.MonkeyPatch, version: str) -> None:
    monkeypatch.setenv("LF_TEST_HTMX", version)

    assert htmx.requested() == version


def test_an_unknown_htmx_version_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LF_TEST_HTMX", "2.0.5")

    with pytest.raises(ImproperlyConfigured, match=r"^LF_TEST_HTMX: '2\.0\.5' is not one of "):
        htmx.requested()


def test_htmx_defaults_to_the_newest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LF_TEST_HTMX", raising=False)

    assert htmx.requested() == htmx.NEWEST == "2.0.11"
