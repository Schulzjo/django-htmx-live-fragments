"""Helpers for the tests of a project that uses the package. Imports no test framework."""

from collections.abc import Iterator
from contextlib import contextmanager

from django_live_fragments.fragments import registry


@contextmanager
def isolated_registry() -> Iterator[None]:
    """Give the block an empty fragment registry, and restore the one before afterwards."""
    saved = dict(registry)
    registry.clear()
    try:
        yield
    finally:
        registry.clear()
        registry.update(saved)
