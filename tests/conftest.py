from collections.abc import Iterator
from importlib.util import find_spec

import pytest

pytest_plugins = ["pytester", "tests.conformance", "tests.timeouts"]

# The browser tests import Playwright, which only the `browser` dependency group installs.
collect_ignore = [] if find_spec("playwright") else ["browser"]


@pytest.fixture
def registry() -> Iterator[None]:
    """An empty fragment registry, so the classes a test defines don't leak into others."""
    from django_live_fragments.testing import isolated_registry

    with isolated_registry():
        yield
