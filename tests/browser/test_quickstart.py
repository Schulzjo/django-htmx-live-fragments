"""The README's quick start in a browser, and the live checks `tests/quickstart.py` runs.

Each test builds a fresh project from the README with this venv's Django and package
(`quickstart.create_project`), serves it under uvicorn, and uses the README's own bus,
`valkey://localhost:6379/0`, which CI's browser job runs as a service. CI's package job
runs the same checks on the built wheel without a browser; here a browser runs the page,
with the vendored htmx as the reader's, and the checks are shown to fail when the quick
start is broken (docs/spec/acceptance.md#packaging-and-documentation).
"""

from __future__ import annotations

import sys
import time
from typing import TYPE_CHECKING

import pytest
from playwright.sync_api import expect

from tests import htmx
from tests import quickstart
from tests.bus_fixtures import IN_CI

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from playwright.sync_api import Page

PACKAGING = "acceptance.md#packaging-and-documentation"
HTMX = quickstart.ROOT / "tests" / "project" / "testapp" / "static" / htmx.static_path(htmx.requested())
REFRESH = "        refresh(room_messages(room.pk))  # sent after commit; nothing on rollback\n"
# Well within the check's own 30 s: a refresh arrives in milliseconds.
SHORT = 5.0


@pytest.fixture
def readme_bus() -> None:
    try:
        quickstart.bus_is_up(quickstart.quick_start_blocks(quickstart.README.read_text()))
    except quickstart.QuickStartError as error:
        message = f"{error} (docker run --rm -p 127.0.0.1:6379:6379 valkey/valkey:8)"
        if IN_CI:
            pytest.fail(message)
        pytest.skip(message)


def _served(tmp_path: Path, readme: str | None = None) -> Iterator[tuple[Path, int]]:
    project = quickstart.create_project(sys.executable, tmp_path, readme=readme, htmx=HTMX)
    quickstart.prepare(sys.executable, project)
    with quickstart.served(sys.executable, project, tmp_path / "uvicorn.log") as port:
        yield project, port


@pytest.fixture
def project(tmp_path: Path, readme_bus: None) -> Iterator[tuple[Path, int]]:
    yield from _served(tmp_path)


@pytest.fixture
def project_without_refresh(tmp_path: Path, readme_bus: None) -> Iterator[tuple[Path, int]]:
    readme = quickstart.README.read_text()
    assert REFRESH in readme
    yield from _served(tmp_path, readme.replace(REFRESH, "        pass\n"))


@pytest.mark.spec(PACKAGING)
@pytest.mark.timeout(120)
def test_the_quick_start_updates_the_page_in_a_browser(page: Page, project: tuple[Path, int]) -> None:
    path, port = project
    quickstart.check_live(sys.executable, path, port)
    page.goto(f"http://127.0.0.1:{port}/")
    fragment = page.locator('[data-lf-fragment="chat.messages"][data-lf-key="1"]')
    expect(fragment).to_contain_text(quickstart.MESSAGE)

    quickstart.post(sys.executable, path, "grace: seen in the browser")

    expect(fragment).to_contain_text("grace: seen in the browser", timeout=15_000)


@pytest.mark.spec(PACKAGING)
@pytest.mark.timeout(120)
def test_the_live_check_fails_when_the_quick_start_publishes_nothing(
    project_without_refresh: tuple[Path, int],
) -> None:
    path, port = project_without_refresh
    started = time.monotonic()

    with pytest.raises(quickstart.QuickStartError, match=r"^no refresh of chat\.messages:1 "):
        quickstart.check_live(sys.executable, path, port, timeout=SHORT)
    # A stream sends a heartbeat every 25 s: only the check's own bounds end it near SHORT.
    assert time.monotonic() - started < 15  # noqa: PLR2004


@pytest.mark.spec(PACKAGING)
@pytest.mark.timeout(120)
def test_the_live_check_fails_on_a_client_script_that_is_not_the_package_s(project: tuple[Path, int]) -> None:
    path, port = project

    with pytest.raises(quickstart.QuickStartError, match=r"doesn't serve the package's client\.js$"):
        quickstart.check_live(sys.executable, path, port, client=b"// another client\n")
