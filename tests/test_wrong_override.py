"""A fragment written wrong shows nothing: `allowed()` fails closed, and the hooks are synchronous.

See docs/spec/fragments.md#livefragment and docs/spec/security.md#attacks-and-expected-results.
"""

from __future__ import annotations

import asyncio
import inspect
import warnings
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any
from typing import cast

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.template import engines
from django.test import AsyncClient
from django.test import Client
from django.test import RequestFactory
from django.test import override_settings

from django_live_fragments import LiveFragment
from django_live_fragments.backends import get_backend
from tests.backends import TrackingBackend
from tests.sse import StreamReader
from tests.sse import now_ms

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

LIVE_FRAGMENT = "fragments.md#livefragment"
ATTACKS = "security.md#attacks-and-expected-results"
WRONG_OVERRIDE = "wrong override"

TOPIC = "topic-wrong-override-5a1c"
NAME = "wrong.probe"

pytestmark = pytest.mark.usefixtures("registry")


def define(name: str = NAME, **attrs: Any) -> type[LiveFragment]:
    """Define a public fragment named `name`, the way a class statement does."""
    namespace: dict[str, Any] = {
        "name": name,
        "template": "testapp/_probe.html",
        "allowed": lambda self: True,
        "refresh_on": lambda self: [TOPIC],
        **attrs,
    }
    return cast("type[LiveFragment]", type("Probe", (LiveFragment,), namespace))


async def _coroutine() -> bool:
    return True


def _generator() -> Iterator[bool]:
    yield True


class _Holder:
    def method(self) -> bool:
        return True


# What a sync allowed() might return by mistake: each is truthy, or None, and none is a bool.
WRONG_RESULTS: dict[str, Callable[[], object]] = {
    "coroutine": _coroutine,
    "generator": _generator,
    "uncalled method": lambda: _Holder().method,
    "tuple": lambda: (True,),
    "None": lambda: None,
    "one": lambda: 1,
}


def _returning(make: Callable[[], object]) -> Callable[[Any], Any]:
    return lambda self: make()


def _hooks() -> list[str]:
    """Every method of `LiveFragment` a subclass overrides: its public functions."""
    return sorted(
        name for name, value in vars(LiveFragment).items() if not name.startswith("_") and inspect.isfunction(value)
    )


@pytest.fixture
def backend() -> Iterator[TrackingBackend]:
    with override_settings(LIVE_FRAGMENTS={"BACKEND": "tests.backends.TrackingBackend", "HEARTBEAT_SECONDS": 0.05}):
        built = get_backend()
        assert isinstance(built, TrackingBackend)
        yield built


@pytest.fixture
def no_unawaited_warning() -> Iterator[None]:
    """Fails the test on a coroutine that was never awaited: a refused one must be closed."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        yield
        import gc

        gc.collect()
    assert [str(w.message) for w in caught if issubclass(w.category, RuntimeWarning)] == []


def _render_tag(name: str = NAME) -> str:
    template = engines["django"].from_string(f'{{% load live_fragments %}}{{% live_fragment "{name}" %}}')
    return template.render({}, RequestFactory().get("/"))


# ---- at definition ----


@pytest.mark.spec(LIVE_FRAGMENT)
@pytest.mark.required(WRONG_OVERRIDE)
def test_an_async_allowed_raises_when_the_fragment_is_defined() -> None:
    async def allowed(self: Any) -> bool:
        return True

    with pytest.raises(ImproperlyConfigured, match=r"Probe\.allowed\(\) is async"):
        define(allowed=allowed)


def test_the_hooks_are_the_ones_the_spec_names() -> None:
    # The walk below covers a hook added later; this pins what it finds today.
    assert _hooks() == ["allowed", "context", "refresh_on", "version"]


@pytest.mark.spec(LIVE_FRAGMENT)
@pytest.mark.parametrize("hook", _hooks())
def test_every_hook_defined_async_raises_when_the_fragment_is_defined(hook: str) -> None:
    async def wrong(self: Any) -> Any:
        return None

    attrs: dict[str, Any] = {hook: wrong}
    with pytest.raises(ImproperlyConfigured, match=rf"Probe\.{hook}\(\) is async"):
        define(**attrs)


@pytest.mark.spec(LIVE_FRAGMENT)
@pytest.mark.parametrize("hook", _hooks())
def test_an_async_generator_hook_raises_when_the_fragment_is_defined(hook: str) -> None:
    async def wrong(self: Any) -> Any:
        yield None

    attrs: dict[str, Any] = {hook: wrong}
    with pytest.raises(ImproperlyConfigured, match=rf"Probe\.{hook}\(\) is async"):
        define(**attrs)


@pytest.mark.spec(LIVE_FRAGMENT)
def test_an_async_hook_inherited_from_an_abstract_base_raises() -> None:
    class Base(LiveFragment):
        async def allowed(self) -> bool:  # type: ignore[override]
            return True

    with pytest.raises(ImproperlyConfigured, match=r"\.allowed\(\) is async"):
        type("Probe", (Base,), {"name": NAME, "template": "testapp/_probe.html"})


@pytest.mark.spec(LIVE_FRAGMENT)
def test_a_key_type_that_isnt_callable_raises_when_the_fragment_is_defined() -> None:
    with pytest.raises(ImproperlyConfigured, match=r"Probe\.key_type must be callable, not 'int'"):
        define(key_type="int")


@pytest.mark.spec(LIVE_FRAGMENT)
def test_sync_hooks_and_a_callable_key_type_define_as_before() -> None:
    cls = define(key_type=int, version=lambda self: "v1", context=lambda self: {"n": 1})

    assert cls.name == NAME


# ---- at each call ----


@pytest.mark.spec(LIVE_FRAGMENT)
@pytest.mark.spec(ATTACKS)
@pytest.mark.required(WRONG_OVERRIDE)
@pytest.mark.parametrize("result", WRONG_RESULTS)
@pytest.mark.usefixtures("no_unawaited_warning")
def test_a_wrong_result_raises_in_the_tag(result: str) -> None:
    define(allowed=_returning(WRONG_RESULTS[result]))

    with pytest.raises(ImproperlyConfigured, match=rf"^{NAME}: allowed\(\) returned "):
        _render_tag()


@pytest.mark.spec(LIVE_FRAGMENT)
@pytest.mark.spec(ATTACKS)
@pytest.mark.required(WRONG_OVERRIDE)
@pytest.mark.parametrize("result", WRONG_RESULTS)
@pytest.mark.usefixtures("no_unawaited_warning")
def test_a_wrong_result_raises_in_the_refresh_view(result: str) -> None:
    define(allowed=_returning(WRONG_RESULTS[result]))

    with pytest.raises(ImproperlyConfigured, match=rf"^{NAME}: allowed\(\) returned "):
        Client().get(f"/_live/f/{NAME}/")


@pytest.mark.spec(LIVE_FRAGMENT)
def test_the_message_names_the_type_returned() -> None:
    define(allowed=_returning(WRONG_RESULTS["tuple"]))

    with pytest.raises(ImproperlyConfigured, match=r"returned tuple, not True or False"):
        _render_tag()


@pytest.mark.spec(LIVE_FRAGMENT)
@pytest.mark.spec(ATTACKS)
@pytest.mark.required(WRONG_OVERRIDE)
@pytest.mark.parametrize("result", WRONG_RESULTS)
@pytest.mark.usefixtures("no_unawaited_warning")
def test_a_wrong_result_is_a_failed_ref_in_the_stream(result: str, backend: TrackingBackend) -> None:
    define(allowed=_returning(WRONG_RESULTS[result]))
    define("wrong.watcher")

    async def connect() -> list[Any]:
        response = await AsyncClient().get(f"/_live/stream/?f={NAME}&f=wrong.watcher&since={now_ms()}")
        assert response.status_code == HTTPStatus.OK
        reader = StreamReader(response)
        try:
            return [await reader.frame() for _ in range(2)]
        finally:
            await reader.close()

    frames = asyncio.run(connect())

    assert frames[1].event == "warning"
    assert frames[1].data == f'{{"failed_refs": ["{NAME}"]}}'
    # The watcher subscribed the topic; the wrong ref added nothing of its own.
    assert backend.subscribed == [[TOPIC]]


@pytest.mark.spec(LIVE_FRAGMENT)
@pytest.mark.parametrize(("allowed", "shown"), [(True, True), (False, False)])
def test_true_and_false_work_as_before(allowed: bool, shown: bool) -> None:  # noqa: FBT001
    define(allowed=lambda self: allowed)

    assert ('data-lf-fragment="wrong.probe"' in _render_tag()) is shown
    response = Client().get(f"/_live/f/{NAME}/")
    assert response.status_code == (HTTPStatus.OK if shown else HTTPStatus.FORBIDDEN)


@pytest.mark.spec(LIVE_FRAGMENT)
@pytest.mark.usefixtures("no_unawaited_warning")
def test_a_version_that_returns_an_awaitable_raises_at_render() -> None:
    def decorated(self: Any) -> Any:
        return _coroutine()

    define(version=decorated)

    with pytest.raises(ImproperlyConfigured, match=rf"^{NAME}: version\(\) returned coroutine"):
        _render_tag()


@pytest.mark.spec(LIVE_FRAGMENT)
def test_an_async_key_type_raises_when_the_fragment_is_defined() -> None:
    async def key_type(key: str) -> str:
        return key

    with pytest.raises(ImproperlyConfigured, match=r"Probe\.key_type\(\) is async"):
        define(key_type=staticmethod(key_type))
