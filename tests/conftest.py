from collections.abc import Iterator
from importlib.util import find_spec

import hypothesis
import pytest

pytest_plugins = ["pytester", "tests.conformance", "tests.timeouts"]

# The budget of the nightly workflow's state machine on a bus, loaded with
# `--hypothesis-profile=nightly` (docs/spec/acceptance.md#randomised-state-testing). It is CI's
# profile with more examples, not derandomised, so each night's seed explores new interleavings.
hypothesis.settings.register_profile(
    "nightly", hypothesis.settings.get_profile("ci"), max_examples=2000, derandomize=False
)

# The browser tests import Playwright, which only the `browser` dependency group installs.
collect_ignore = [] if find_spec("playwright") else ["browser"]


@pytest.fixture
def registry() -> Iterator[None]:
    """An empty fragment registry, so the classes a test defines don't leak into others."""
    from django_live_fragments.testing import isolated_registry

    with isolated_registry():
        yield
