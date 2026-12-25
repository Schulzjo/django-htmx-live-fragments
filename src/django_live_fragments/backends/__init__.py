"""The backend a process publishes and subscribes through (docs/spec/backends.md)."""

import threading

from django.utils.module_loading import import_string

from django_live_fragments import conf
from django_live_fragments.backends.base import Backend

_lock = threading.Lock()
_built: tuple[conf.Settings, Backend] | None = None


def get_backend() -> Backend:
    """The process's one backend, built from the settings on first use and after they change."""
    global _built  # noqa: PLW0603
    with _lock:
        # conf's cache is cleared when LIVE_FRAGMENTS changes, so new settings are a new object.
        current = conf.live_settings()
        if _built is None or _built[0] is not current:
            _built = (current, _build(current.BACKEND))
        return _built[1]


def _build(path: str) -> Backend:
    """What calling the `BACKEND` at `path` gives; system check E002 builds it the same way."""
    built: Backend = import_string(path)()
    return built
