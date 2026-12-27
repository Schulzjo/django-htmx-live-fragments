"""Probe fragments' plans: what the refresh view answers to a probe's next request.

A browser test sets a probe's plan through the server (`POST /probes/<key>/`), as it
changes any data. The middleware numbers each of the probe's refresh-view requests, waits
the plan's delay for that number, and sets the status the probe fragments then make the
real refresh view answer (`fragments.py`): 403 through `allowed()`, 404 through
`key_type`, 500 by raising. Any other status the middleware answers itself, in front of the
view, as an app's middleware or a rate limiter would: with `LF-Response: 1` when the plan
says `mark`. On the stream path, the middleware numbers each connect that names a planned
probe, and the plan's `raises` says whether the probe's `allowed()` raises in that connect,
its `skips` whether it returns False there.
A probe without a plan renders as any fragment does.
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import re
import threading
import time
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import cast

from asgiref.sync import iscoroutinefunction
from django.http import HttpResponse
from django.shortcuts import render
from django.utils.decorators import sync_and_async_middleware
from django.views.decorators.http import require_POST

from tests import htmx
from tests.project.testapp import services

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from collections.abc import Callable

    from django.http import HttpRequest

# A probe fragment's refresh URL, under the test project's `_live/` include.
# The statuses the refresh view answers for a probe; the middleware answers any other itself.
VIEW_STATUSES = frozenset({HTTPStatus.OK, HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND, HTTPStatus.INTERNAL_SERVER_ERROR})
REFRESH_PATH = re.compile(r"/_live/f/testapp\.probe(?:_row|_item)?/(?P<key>[A-Za-z0-9_-]+)/")
STREAM_PATH = "/_live/stream/"
STREAM_REF = re.compile(r"testapp\.probe(?:_row|_item)?:(?P<key>[A-Za-z0-9_-]+)")
PAGE_LISTS = ("f", "row", "item")


@dataclasses.dataclass(frozen=True)
class Plan:
    """Statuses and delays (ms) by request number, the last repeating; children and a button."""

    statuses: tuple[int, ...] = (HTTPStatus.OK,)
    delays: tuple[int, ...] = (0,)
    children: tuple[str, ...] = ()
    # The query string of the button's `hx-post` (`delay=…`, `trigger=…`); None for no button.
    button: str | None = None
    # Where the button's `hx-target="#main"` sits: "own" on it, "around" on a `<div>` around it.
    target: str | None = None
    # The `href` of an `<a class="probe-link">` inside the probe; None for no link.
    link: str | None = None
    # The topic the probe refreshes on, so that probes can share one; None for its key.
    topic: str | None = None
    # The children directly inside the wrapper, without the `<div class="children">` around them.
    bare: bool = False
    # Whether the middleware's own answers carry `LF-Response: 1`, as the view's do.
    mark: bool = False
    # By stream connect naming the probe, the last repeating: 1 when its `allowed()` raises.
    raises: tuple[int, ...] = (0,)
    # By stream connect naming the probe, the last repeating: 1 when its `allowed()` is false.
    skips: tuple[int, ...] = (0,)
    # Whether a cache in front of the refresh view serves the probe's first 200 to every request after it.
    cache: bool = False


@dataclasses.dataclass(frozen=True)
class Planned:
    """What the plan says for one refresh-view request of the probe `key`."""

    key: str
    status: int
    delay: int
    mark: bool
    cache: bool

    def store(self, response: HttpResponse) -> HttpResponse:
        """Keeps the response of a caching probe's first 200."""
        if self.cache and response.status_code == HTTPStatus.OK:
            with _lock:
                _cached.setdefault(self.key, response.content)
        return response

    def answer(self) -> HttpResponse | None:
        """The middleware's own response, for a status the view doesn't answer or a cached
        render; else None."""
        with _lock:
            cached = _cached.get(self.key) if self.cache else None
        if cached is not None:
            response = HttpResponse(cached)
            response["LF-Response"] = "1"
            return response
        if self.status in VIEW_STATUSES:
            return None
        response = HttpResponse('<p class="foreign">answered in front of the view</p>', status=self.status)
        if self.mark:
            response["LF-Response"] = "1"
        return response


_lock = threading.Lock()
_plans: dict[str, Plan] = {}
_requests: dict[str, int] = {}
_connects: dict[str, int] = {}
_versions: dict[str, str] = {}
# The body of each caching probe's first 200, which its later refresh-view requests get.
_cached: dict[str, bytes] = {}
_current: contextvars.ContextVar[Planned | None] = contextvars.ContextVar("probe", default=None)
# The probes whose `allowed()` raises in the stream connect being served.
_raising: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar("raising", default=frozenset())
# The probes whose `allowed()` is false in the stream connect being served.
_skipping: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar("skipping", default=frozenset())


def plan(key: str) -> Plan:
    with _lock:
        return _plans.get(key, Plan())


def requests(key: str) -> int:
    """How many refresh-view requests of the probe `key` have reached the view so far."""
    with _lock:
        return _requests.get(key, 0)


def planned_status(key: object) -> int:
    """The status the request being served must answer for the probe `key`: 200 unless its
    plan says otherwise, and 200 for any other probe the request renders, such as a child."""
    current = _current.get()
    if current is None or current.key != key:
        return HTTPStatus.OK
    return current.status


def version(key: object) -> str | None:
    """The probe `key`'s version, as `set_version` last set it; None until then."""
    with _lock:
        return _versions.get(key) if isinstance(key, str) else None


def raises(key: object) -> bool:
    """Whether the probe `key`'s `allowed()` raises in the request being served."""
    return key in _raising.get()


def skips(key: object) -> bool:
    """Whether the probe `key`'s `allowed()` is false in the request being served."""
    return key in _skipping.get()


def _connect(request: HttpRequest) -> None:
    """Numbers this stream connect for each planned probe it names, and sets those that raise
    and those it skips."""
    keys = {match["key"] for ref in request.GET.getlist("f") if (match := STREAM_REF.fullmatch(ref))}
    raising = set()
    skipping = set()
    with _lock:
        for key in keys & _plans.keys():
            n = _connects[key] = _connects.get(key, 0) + 1
            plan = _plans[key]
            if plan.raises[min(n, len(plan.raises)) - 1]:
                raising.add(key)
            if plan.skips[min(n, len(plan.skips)) - 1]:
                skipping.add(key)
    _raising.set(frozenset(raising))
    _skipping.set(frozenset(skipping))


def _start(request: HttpRequest) -> Planned | None:
    if request.path == STREAM_PATH:
        _connect(request)
        return None
    match = REFRESH_PATH.fullmatch(request.path)
    if match is None:
        return None
    key = match["key"]
    with _lock:
        if key not in _plans:
            return None
        n = _requests[key] = _requests.get(key, 0) + 1
        steps = _plans[key]
    planned = Planned(
        key,
        steps.statuses[min(n, len(steps.statuses)) - 1],
        steps.delays[min(n, len(steps.delays)) - 1],
        steps.mark,
        steps.cache,
    )
    _current.set(planned)
    return planned


@sync_and_async_middleware
def probe_middleware(
    get_response: Callable[[HttpRequest], HttpResponse | Awaitable[HttpResponse]],
) -> Callable[[HttpRequest], HttpResponse | Awaitable[HttpResponse]]:
    if iscoroutinefunction(get_response):

        async def middleware(request: HttpRequest) -> HttpResponse:
            planned = _start(request)
            if planned is not None and planned.delay:
                await asyncio.sleep(planned.delay / 1000)
            if planned is not None and (answer := planned.answer()) is not None:
                return answer
            response = await cast("Awaitable[HttpResponse]", get_response(request))
            return response if planned is None else planned.store(response)

        return middleware

    def sync_middleware(request: HttpRequest) -> HttpResponse:
        planned = _start(request)
        if planned is not None and planned.delay:
            time.sleep(planned.delay / 1000)
        if planned is not None and (answer := planned.answer()) is not None:
            return answer
        response = cast("HttpResponse", get_response(request))
        return response if planned is None else planned.store(response)

    return sync_middleware


def _numbers(value: str) -> tuple[int, ...]:
    return tuple(int(number) for number in value.split(","))


@require_POST
def set_plan(request: HttpRequest, key: str) -> HttpResponse:
    """The probe `key`'s plan, from the form fields `statuses`, `delays` (comma-separated),
    `children` (comma-separated keys), `button`, `target`, `link`, `topic`, `raises` and
    `skips` (comma-separated), and `bare`, `mark` and `cache` (any value); a field left out keeps its
    default."""
    data = request.POST
    new = Plan(
        statuses=_numbers(data["statuses"]) if "statuses" in data else Plan.statuses,
        delays=_numbers(data["delays"]) if "delays" in data else Plan.delays,
        children=tuple(data["children"].split(",")) if data.get("children") else (),
        button=data.get("button"),
        target=data.get("target"),
        link=data.get("link"),
        topic=data.get("topic"),
        bare="bare" in data,
        mark="mark" in data,
        raises=_numbers(data["raises"]) if "raises" in data else Plan.raises,
        skips=_numbers(data["skips"]) if "skips" in data else Plan.skips,
        cache="cache" in data,
    )
    with _lock:
        _cached.pop(key, None)
        _plans[key] = new
        _requests[key] = 0
        _connects[key] = 0
    return HttpResponse("planned")


@require_POST
def set_version(request: HttpRequest, key: str) -> HttpResponse:
    """Sets the probe `key`'s version from the form field `version`, and publishes nothing: a
    write that doesn't call `refresh()`."""
    with _lock:
        _versions[key] = request.POST["version"]
    return HttpResponse("set")


@require_POST
def post(request: HttpRequest) -> HttpResponse:
    """A probe's button: answers after `delay` ms with `status` (200 by default), with
    `HX-Trigger: <trigger>` if given."""
    time.sleep(int(request.GET.get("delay", "0")) / 1000)
    response = HttpResponse("<b>posted</b>", status=int(request.GET.get("status", HTTPStatus.OK)))
    if "trigger" in request.GET:
        response["HX-Trigger"] = request.GET["trigger"]
    return response


@require_POST
def publish(request: HttpRequest, topic: str) -> HttpResponse:
    """Publishes a probe topic: a probe's key, or the `topic` its plan names."""
    services.publish_probe(topic)
    return HttpResponse("published")


def page(request: HttpRequest) -> HttpResponse:
    """Probes in `#root` (`f`), in a table (`row`) and in a list (`item`), each repeatable;
    `body` sets `<body>`'s attributes (`inherit` or `boost`), and each `attr=<name>=<value>`
    one more; `ext=response-targets` loads that extension, `link` adds an `<a id="link">`, and
    `client` loads the client: `head` after htmx, `first` before it, with `verify` set
    verify mode on. `report` loads the script of recipes.md#watching-verify-mode-in-production."""
    context: dict[str, object] = {name: request.GET.getlist(name) for name in PAGE_LISTS}
    context["body"] = request.GET.get("body", "")
    context["attributes"] = [attribute.partition("=")[::2] for attribute in request.GET.getlist("attr")]
    context["extension"] = htmx.RESPONSE_TARGETS if request.GET.get("ext") == "response-targets" else ""
    context["link"] = request.GET.get("link", "")
    context["client"] = request.GET.get("client", "")
    context["verify"] = "verify" in request.GET
    context["report"] = "report" in request.GET
    return render(request, "testapp/probe_page.html", context)
