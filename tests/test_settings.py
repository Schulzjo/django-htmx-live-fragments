"""`LIVE_FRAGMENTS`, its defaults and checks, the module constants, and the exceptions."""

import ast
import importlib
import inspect
import math
import pkgutil
from dataclasses import fields
from typing import Any

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings

import django_live_fragments
from django_live_fragments import conf

DEFAULTS = {
    "BACKEND": "django_live_fragments.backends.memory.MemoryBackend",
    "BACKEND_URL": "valkey://localhost:6379/0",
    "HEARTBEAT_SECONDS": 25,
    "STREAM_MAX_AGE": 900,
}


def _as_dict(settings: conf.Settings) -> dict[str, Any]:
    return {key: getattr(settings, key) for key in DEFAULTS}


@pytest.mark.spec("settings.md#settings")
def test_every_key_has_its_default() -> None:
    from django.conf import settings

    assert not hasattr(settings, "LIVE_FRAGMENTS")

    assert _as_dict(conf.live_settings()) == DEFAULTS


@pytest.mark.spec("settings.md#settings")
@override_settings(LIVE_FRAGMENTS={})
def test_an_empty_dict_is_every_default() -> None:
    assert _as_dict(conf.live_settings()) == DEFAULTS


@pytest.mark.spec("settings.md#settings")
@override_settings(LIVE_FRAGMENTS={"BACKEND_URL": "redis://bus:6379/1"})
def test_a_key_given_keeps_the_others_at_their_defaults() -> None:
    assert _as_dict(conf.live_settings()) == DEFAULTS | {"BACKEND_URL": "redis://bus:6379/1"}


@pytest.mark.spec("settings.md#settings")
@pytest.mark.parametrize(
    ("heartbeat", "max_age"),
    [(0.5, 1.5), (10, 21), (10, 20.5), (25.0, 900)],
)
def test_ints_and_floats_in_range_are_accepted(heartbeat: float, max_age: float) -> None:
    given = {"HEARTBEAT_SECONDS": heartbeat, "STREAM_MAX_AGE": max_age}
    with override_settings(LIVE_FRAGMENTS=given):
        settings = conf.live_settings()

    assert (heartbeat, max_age) == (settings.HEARTBEAT_SECONDS, settings.STREAM_MAX_AGE)


@pytest.mark.spec("settings.md#settings")
@pytest.mark.parametrize("value", [None, [], "BACKEND", (("BACKEND", "x"),)])
def test_live_fragments_not_a_dict_raises(value: object) -> None:
    with override_settings(LIVE_FRAGMENTS=value), pytest.raises(ImproperlyConfigured) as raised:
        conf.live_settings()

    assert type(raised.value) is ImproperlyConfigured
    assert str(raised.value).startswith("LIVE_FRAGMENTS must be a dict")


@pytest.mark.spec("settings.md#settings")
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("BACKEND", 1),
        ("BACKEND", None),
        ("BACKEND_URL", None),
        ("BACKEND_URL", b"valkey://localhost:6379/0"),
        ("HEARTBEAT_SECONDS", "25"),
        ("HEARTBEAT_SECONDS", None),
        ("HEARTBEAT_SECONDS", True),
        ("STREAM_MAX_AGE", "900"),
        ("STREAM_MAX_AGE", True),
    ],
)
def test_a_value_of_the_wrong_type_raises_naming_its_key(key: str, value: object) -> None:
    # A heartbeat small enough that only its type can fail `STREAM_MAX_AGE=True`.
    given = {"HEARTBEAT_SECONDS": 0.25} | {key: value}
    with (
        override_settings(LIVE_FRAGMENTS=given),
        pytest.raises(ImproperlyConfigured) as raised,
    ):
        conf.live_settings()

    assert type(raised.value) is ImproperlyConfigured
    assert str(raised.value).startswith(f"LIVE_FRAGMENTS[{key!r}]")


@pytest.mark.spec("settings.md#settings")
@pytest.mark.parametrize(
    ("given", "key"),
    [
        ({"HEARTBEAT_SECONDS": 0}, "HEARTBEAT_SECONDS"),
        ({"HEARTBEAT_SECONDS": -1}, "HEARTBEAT_SECONDS"),
        ({"HEARTBEAT_SECONDS": math.nan}, "HEARTBEAT_SECONDS"),
        ({"HEARTBEAT_SECONDS": math.inf, "STREAM_MAX_AGE": math.inf}, "HEARTBEAT_SECONDS"),
        ({"STREAM_MAX_AGE": 50}, "STREAM_MAX_AGE"),
        ({"STREAM_MAX_AGE": 49.9}, "STREAM_MAX_AGE"),
        ({"STREAM_MAX_AGE": math.inf}, "STREAM_MAX_AGE"),
        ({"STREAM_MAX_AGE": math.nan}, "STREAM_MAX_AGE"),
        ({"HEARTBEAT_SECONDS": 10, "STREAM_MAX_AGE": 20}, "STREAM_MAX_AGE"),
        ({"HEARTBEAT_SECONDS": 500}, "STREAM_MAX_AGE"),
        ({"HEARTBEAT_SECONDS": 10**400}, "HEARTBEAT_SECONDS"),
        ({"STREAM_MAX_AGE": 10**400}, "STREAM_MAX_AGE"),
    ],
)
def test_a_value_out_of_range_raises_naming_its_key(given: dict[str, float], key: str) -> None:
    with override_settings(LIVE_FRAGMENTS=given), pytest.raises(ImproperlyConfigured) as raised:
        conf.live_settings()

    assert type(raised.value) is ImproperlyConfigured
    assert str(raised.value).startswith(f"LIVE_FRAGMENTS[{key!r}]")


@pytest.mark.spec("settings.md#settings")
def test_settings_are_checked_when_first_read() -> None:
    with override_settings(LIVE_FRAGMENTS={"HEARTBEAT_SECONDS": -1}):
        with pytest.raises(ImproperlyConfigured):
            conf.live_settings()
        with pytest.raises(ImproperlyConfigured):
            conf.live_settings()


def test_a_changed_live_fragments_is_read_again() -> None:
    assert _as_dict(conf.live_settings()) == DEFAULTS

    changed = {"HEARTBEAT_SECONDS": 5}
    with override_settings(LIVE_FRAGMENTS=changed):
        assert _as_dict(conf.live_settings()) == DEFAULTS | changed

    assert _as_dict(conf.live_settings()) == DEFAULTS


@pytest.mark.spec("settings.md#module-constants")
@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MAX_REFS", 200),
        ("CATCH_UP_MARGIN", 5),
        ("LAST_PUBLISHED_TTL", 3600),
        ("PUBLISH_TIMEOUT", 2),
        ("CONNECT_TIMEOUT", 5),
        ("QUEUE_SIZE", 1000),
        ("LIVENESS_INTERVAL", 10),
        ("RECONNECT_BACKOFF", (0.5, 5)),
        ("SUBSCRIBE_BATCH", 10_000),
    ],
)
def test_module_constants_have_their_values(name: str, value: object) -> None:
    assert getattr(conf, name) == value


@pytest.mark.spec("settings.md#exceptions")
def test_the_package_has_no_exception_class_of_its_own() -> None:
    modules = [
        importlib.import_module(info.name)
        for info in pkgutil.walk_packages(django_live_fragments.__path__, prefix=f"{django_live_fragments.__name__}.")
    ]
    exceptions = [
        f"{module.__name__}.{name}"
        for module in [django_live_fragments, *modules]
        for name, member in inspect.getmembers(module, inspect.isclass)
        if member.__module__ == module.__name__ and issubclass(member, BaseException)
    ]

    assert "django_live_fragments.conf" in {module.__name__ for module in modules}
    assert exceptions == []


CONSTANTS = [
    "MAX_REFS",
    "CATCH_UP_MARGIN",
    "LAST_PUBLISHED_TTL",
    "PUBLISH_TIMEOUT",
    "CONNECT_TIMEOUT",
    "QUEUE_SIZE",
    "LIVENESS_INTERVAL",
    "RECONNECT_BACKOFF",
    "SUBSCRIBE_BATCH",
]


@pytest.mark.spec("settings.md#module-constants")
def test_module_constants_are_not_configurable() -> None:
    before = {name: getattr(conf, name) for name in CONSTANTS}

    with override_settings(LIVE_FRAGMENTS=dict.fromkeys(CONSTANTS, 1)):
        settings = conf.live_settings()
        after = {name: getattr(conf, name) for name in CONSTANTS}

    assert after == before
    assert [field.name for field in fields(settings)] == list(DEFAULTS)


@pytest.mark.spec("settings.md#module-constants")
def test_module_constants_are_literals() -> None:
    # A constant read from LIVE_FRAGMENTS when conf is imported escapes the test above:
    # conf is imported before any override_settings.
    tree = ast.parse(inspect.getsource(conf))
    assigned = {
        target.id: node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }

    not_literal = []
    for name in CONSTANTS:
        try:
            ast.literal_eval(assigned[name])
        except ValueError:
            not_literal.append(name)

    assert not_literal == []
