"""Browser tests: Playwright against the test project, served by uvicorn in a subprocess (`tests/workers.py`)."""

from collections.abc import Iterator

import pytest

from tests.workers import Worker


def pytest_itemcollected(item: pytest.Item) -> None:
    # Every test under this directory is a browser test, marked or not: an unmarked one
    # would run in the server tier, where no browser is installed.
    item.add_marker(pytest.mark.browser)


@pytest.fixture(scope="session")
def live_url() -> Iterator[str]:
    """The base URL of the test project under uvicorn, without a trailing slash."""
    worker = Worker("live")
    try:
        worker.start()
    except RuntimeError as error:
        pytest.fail(str(error))
    try:
        yield worker.url
    finally:
        worker.stop()
