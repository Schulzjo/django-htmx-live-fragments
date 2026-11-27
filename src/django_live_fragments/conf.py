"""The package's settings and constants, and the only reader of `LIVE_FRAGMENTS`.

See docs/spec/settings.md. Times are in seconds.
"""

import math
import threading
from dataclasses import dataclass
from dataclasses import fields
from functools import cache
from typing import Any

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.signals import setting_changed
from django.dispatch import receiver

MAX_REFS = 200
CATCH_UP_MARGIN = 5.0
LAST_PUBLISHED_TTL = 3600.0
PUBLISH_TIMEOUT = 2.0
CONNECT_TIMEOUT = 5.0
QUEUE_SIZE = 1000
LIVENESS_INTERVAL = 10.0
# The first bound of the listener's random reconnect delay, and the most it doubles to.
RECONNECT_BACKOFF = (0.5, 5.0)
SUBSCRIBE_BATCH = 10_000


@dataclass(frozen=True)
class Settings:
    """`LIVE_FRAGMENTS`, checked and with its defaults: one field per key it may hold."""

    BACKEND: str = "django_live_fragments.backends.memory.MemoryBackend"
    BACKEND_URL: str = "valkey://localhost:6379/0"
    HEARTBEAT_SECONDS: float = 25
    STREAM_MAX_AGE: float = 900


_reading = threading.Lock()


def live_settings() -> Settings:
    """Read and check `LIVE_FRAGMENTS` on first use, and again after it changes."""
    # One reader at a time: functools.cache lets racing first callers each build their own
    # Settings, and get_backend() takes another Settings object for changed settings.
    with _reading:
        return _read_settings()


@cache
def _read_settings() -> Settings:
    given = getattr(settings, "LIVE_FRAGMENTS", {})
    if not isinstance(given, dict):
        msg = f"LIVE_FRAGMENTS must be a dict, not {type(given).__name__}."
        raise ImproperlyConfigured(msg)
    known = {field.name for field in fields(Settings)}
    result = Settings(**{key: value for key, value in given.items() if key in known})

    _require_type(result, "BACKEND", str, "a str")
    _require_type(result, "BACKEND_URL", str, "a str")
    _require_number(result, "HEARTBEAT_SECONDS")
    _require_number(result, "STREAM_MAX_AGE")
    if not (_is_finite(result.HEARTBEAT_SECONDS) and result.HEARTBEAT_SECONDS > 0):
        _reject(result, "HEARTBEAT_SECONDS", "must be positive and finite")
    if not (_is_finite(result.STREAM_MAX_AGE) and result.STREAM_MAX_AGE > 2 * result.HEARTBEAT_SECONDS):
        _reject(
            result,
            "STREAM_MAX_AGE",
            f"must be finite and greater than twice HEARTBEAT_SECONDS ({result.HEARTBEAT_SECONDS!r})",
        )
    return result


def unknown_keys() -> list[object]:
    """The keys of `LIVE_FRAGMENTS` that name no setting, after the settings are checked."""
    live_settings()
    known = {field.name for field in fields(Settings)}
    return [key for key in getattr(settings, "LIVE_FRAGMENTS", {}) if key not in known]


def _require_type(result: Settings, key: str, kind: type, described: str) -> None:
    if not isinstance(getattr(result, key), kind):
        _reject(result, key, f"must be {described}")


def _require_number(result: Settings, key: str) -> None:
    value = getattr(result, key)
    # bool is an int, and True is no number of seconds.
    if isinstance(value, bool) or not isinstance(value, int | float):
        _reject(result, key, "must be an int or a float")


def _is_finite(value: float) -> bool:
    # An int too large for a float makes math.isfinite() raise OverflowError.
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _reject(result: Settings, key: str, reason: str) -> None:
    value: Any = getattr(result, key)
    msg = f"LIVE_FRAGMENTS[{key!r}] {reason}, not {value!r}."
    raise ImproperlyConfigured(msg)


def debug() -> bool:
    """Django's `DEBUG`, read here so that every setting the package reads is read in one module."""
    return bool(settings.DEBUG)


@receiver(setting_changed)
def _forget_settings(*, setting: str, **kwargs: object) -> None:
    if setting == "LIVE_FRAGMENTS":
        _read_settings.cache_clear()
