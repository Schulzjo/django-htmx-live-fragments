"""`render_fragment`, the wrapper, the request's start and the refresh routes.

See docs/spec/fragments.md#one-render-path.
"""

from __future__ import annotations

import asyncio
import time
from html.parser import HTMLParser
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any
from typing import cast

import pytest
from django.core.handlers.asgi import ASGIHandler
from django.http import HttpRequest
from django.template import engines
from django.test import AsyncRequestFactory
from django.test import RequestFactory
from django.test import override_settings
from django.urls import include
from django.urls import path

from django_live_fragments import fragments
from django_live_fragments import rendering

if TYPE_CHECKING:
    from collections.abc import Iterator
    from collections.abc import Mapping

    from django.http import HttpRequest
    from django.test import AsyncClient
    from django.test import Client

ONE_RENDER_PATH = "fragments.md#one-render-path"
REFRESH_VIEW = "fragments.md#the-refresh-view"
REFS_AND_KEYS = "wire-format.md#refs-and-keys"

pytestmark = pytest.mark.usefixtures("registry", "probe_templates")

PROBE_TEMPLATES = {
    "probe.html": "<p>hello</p>",
    "probe_context.html": "{{ fragment.name }}|{{ key }}|{{ extra }}",
    "probe_clash.html": "{{ fragment }}|{{ key }}|{{ extra }}",
    "probe_request.html": "{% csrf_token %}|{{ user.is_anonymous }}|{{ request.path }}",
}

DISINHERITED = "hx-target hx-swap hx-sync hx-select hx-select-oob hx-confirm hx-prompt hx-push-url hx-replace-url"

# The wrapper's attributes, as fragments.md#one-render-path shows them, but for the ref's own.
CLOSED_TO_HTMX = {
    "hx-trigger": "lf:refresh consume",
    "hx-target": "this",
    "hx-swap": "outerHTML transition:false swap:0s",
    "hx-sync": "this:replace",
    "hx-select": "unset",
    "hx-select-oob": "unset",
    "hx-confirm": "unset",
    "hx-prompt": "unset",
    "hx-push-url": "false",
    "hx-replace-url": "false",
    "hx-disinherit": DISINHERITED,
}

# Long enough that a time taken after it can't pass for one taken before it.
SLOW_SECONDS = 0.3

# A URLconf that includes the package somewhere other than `_live/`.
urlpatterns = [path("elsewhere/", include("django_live_fragments.urls"))]


@pytest.fixture
def probe_templates() -> Iterator[None]:
    templates = [
        {
            "BACKEND": "django.template.backends.django.DjangoTemplates",
            "OPTIONS": {
                "context_processors": [
                    "django.template.context_processors.request",
                    "django.contrib.auth.context_processors.auth",
                ],
                "loaders": [("django.template.loaders.locmem.Loader", PROBE_TEMPLATES)],
            },
        },
    ]
    with override_settings(TEMPLATES=templates):
        yield


def define(name: str = "probe.fragment", **attrs: Any) -> type[fragments.LiveFragment]:
    """Define a public fragment class named `name`, the way a class statement does."""
    namespace = {"name": name, "template": "probe.html", "allowed": lambda self: True, **attrs}
    return cast("type[fragments.LiveFragment]", type("Probe", (fragments.LiveFragment,), namespace))


def define_slow() -> type[fragments.LiveFragment]:
    """A fragment whose `allowed()` takes `SLOW_SECONDS`, so the view runs that long before rendering."""

    def allowed(self: fragments.LiveFragment) -> bool:
        time.sleep(SLOW_SECONDS)
        return True

    return define("probe.slow", allowed=allowed)


class Wrapper(HTMLParser):
    """The outermost element of an HTML string: its tag, its attributes, and what it holds."""

    def __init__(self, html: str) -> None:
        super().__init__(convert_charrefs=True)
        self.tag = ""
        self.attrs: list[tuple[str, str | None]] = []
        self.feed(html)
        self.close()
        assert self.tag, f"no element in {html!r}"
        end = f"</{self.tag}>"
        start_end = html.index(">") + 1
        assert html.endswith(end), f"{html!r} doesn't end with {end}"
        self.inner = html[start_end : -len(end)]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if not self.tag:
            self.tag, self.attrs = tag, attrs

    @property
    def attributes(self) -> dict[str, str | None]:
        names = [name for name, _ in self.attrs]
        assert len(names) == len(set(names)), f"an attribute repeats: {names}"
        return dict(self.attrs)


def at_of(html: str) -> int:
    value = Wrapper(html).attributes["data-lf-at"]
    assert value is not None
    assert value.isdigit(), value
    return int(value)


def now_ms() -> int:
    return time.time_ns() // 1_000_000


# The wrapper


@pytest.mark.spec(ONE_RENDER_PATH)
def test_the_wrapper_of_a_keyed_fragment(rf: RequestFactory) -> None:
    probe = define()

    wrapper = Wrapper(rendering.render_fragment(probe(rf.get("/"), "2")))

    attributes = wrapper.attributes
    assert wrapper.tag == "div"
    assert attributes == {
        "data-lf-fragment": "probe.fragment",
        "data-lf-key": "2",
        "data-lf-at": attributes["data-lf-at"],
        "hx-get": "/_live/f/probe.fragment/2/",
        **CLOSED_TO_HTMX,
    }
    assert wrapper.inner == "<p>hello</p>"


@pytest.mark.spec(ONE_RENDER_PATH)
def test_an_unkeyed_fragment_has_no_key_and_the_short_url(rf: RequestFactory) -> None:
    probe = define()

    attributes = Wrapper(rendering.render_fragment(probe(rf.get("/")))).attributes

    assert "data-lf-key" not in attributes
    assert attributes == {
        "data-lf-fragment": "probe.fragment",
        "data-lf-at": attributes["data-lf-at"],
        "hx-get": "/_live/f/probe.fragment/",
        **CLOSED_TO_HTMX,
    }


@pytest.mark.spec(ONE_RENDER_PATH)
@pytest.mark.parametrize("tag", ["tr", "li", "my-widget"])
def test_the_wrapper_element_is_the_fragments_tag(rf: RequestFactory, tag: str) -> None:
    request = rf.get("/")
    div = Wrapper(rendering.render_fragment(define("probe.div")(request, "2")))

    wrapper = Wrapper(rendering.render_fragment(define("probe.tagged", tag=tag)(request, "2")))

    assert wrapper.tag == tag
    assert wrapper.inner == "<p>hello</p>"
    assert {**wrapper.attributes, "data-lf-fragment": None, "hx-get": None} == {
        **div.attributes,
        "data-lf-fragment": None,
        "hx-get": None,
    }


@pytest.mark.spec(ONE_RENDER_PATH)
@pytest.mark.parametrize("version", ["12:3", 'a"b<c>&d'])
def test_data_lf_version_carries_version(rf: RequestFactory, version: str) -> None:
    request = rf.get("/")
    versioned = define("probe.versioned", version=lambda self: version)
    unversioned = define("probe.unversioned")

    assert Wrapper(rendering.render_fragment(versioned(request))).attributes["data-lf-version"] == version
    assert "data-lf-version" not in Wrapper(rendering.render_fragment(unversioned(request))).attributes


@pytest.mark.spec(ONE_RENDER_PATH)
def test_version_is_called_before_the_template_renders(rf: RequestFactory) -> None:
    calls: list[str] = []

    class Rendered:
        def __str__(self) -> str:
            calls.append("render")
            return "x"

    def version(self: fragments.LiveFragment) -> str:
        calls.append("version")
        return "1"

    probe = define(
        "probe.ordered",
        template="probe_context.html",
        context=lambda self: {"extra": Rendered()},
        version=version,
    )

    rendering.render_fragment(probe(rf.get("/"), "2"))

    assert calls == ["version", "render"]


@pytest.mark.spec(ONE_RENDER_PATH)
def test_the_context_is_context_plus_fragment_and_key(rf: RequestFactory) -> None:
    request = rf.get("/")
    plain = define("probe.plain", template="probe_context.html", context=lambda self: {"extra": "x"})
    clashing = define(
        "probe.clashing",
        template="probe_clash.html",
        context=lambda self: {"fragment": "mine", "key": "theirs", "extra": "y"},
    )

    assert Wrapper(rendering.render_fragment(plain(request, "2"))).inner == "probe.plain|2|x"
    assert Wrapper(rendering.render_fragment(clashing(request, "2"))).inner == "mine|theirs|y"


@pytest.mark.spec(ONE_RENDER_PATH)
def test_the_template_is_rendered_with_the_request(rf: RequestFactory) -> None:
    probe = define(template="probe_request.html")

    inner = Wrapper(rendering.render_fragment(probe(rf.get("/somewhere/")))).inner

    token, anonymous, request_path = inner.split("|")
    assert 'name="csrfmiddlewaretoken"' in token
    assert anonymous == "True"
    assert request_path == "/somewhere/"


# The requests `record_processor` ran for.
processed: list[HttpRequest] = []


def record_processor(request: HttpRequest) -> dict[str, object]:
    processed.append(request)
    return {}


@pytest.mark.spec(ONE_RENDER_PATH)
def test_context_processors_run_once_per_fragment_and_once_for_the_page(rf: RequestFactory) -> None:
    define()
    processed.clear()
    request = rf.get("/")
    options = {
        "context_processors": [f"{__name__}.record_processor"],
        "loaders": [("django.template.loaders.locmem.Loader", PROBE_TEMPLATES)],
    }
    templates = [{"BACKEND": "django.template.backends.django.DjangoTemplates", "OPTIONS": options}]

    with override_settings(TEMPLATES=templates):
        page = engines["django"].from_string(
            "{% load live_fragments %}{% for n in keys %}{% live_fragment 'probe.fragment' key=n %}{% endfor %}"
        )
        html = page.render({"keys": range(4)}, request)

    assert html.count("<p>hello</p>") == 4  # noqa: PLR2004
    assert processed == [request] * 5


@pytest.mark.spec(ONE_RENDER_PATH)
@pytest.mark.spec(REFS_AND_KEYS)
@override_settings(ROOT_URLCONF=__name__)
def test_hx_get_is_under_wherever_the_urls_are_included(rf: RequestFactory) -> None:
    probe = define()
    request = rf.get("/")

    assert Wrapper(rendering.render_fragment(probe(request, "2"))).attributes["hx-get"] == (
        "/elsewhere/f/probe.fragment/2/"
    )
    assert Wrapper(rendering.render_fragment(probe(request))).attributes["hx-get"] == "/elsewhere/f/probe.fragment/"


@pytest.mark.spec(ONE_RENDER_PATH)
def test_data_lf_is_the_only_attribute_prefix(rf: RequestFactory) -> None:
    probe = define(version=lambda self: "1")

    attributes = Wrapper(rendering.render_fragment(probe(rf.get("/"), "2"))).attributes

    assert {"data-lf-fragment", "data-lf-key", "data-lf-at", "data-lf-version"} <= attributes.keys()
    assert all(name.startswith(("data-lf-", "hx-")) for name in attributes)


# The request's start


async def asgi_get(url: str) -> tuple[int, bytes]:
    """A GET through Django's `ASGIHandler`, as an ASGI server sends it."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": url,
        "raw_path": url.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"testserver")],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }
    requested = False
    disconnected = asyncio.Event()

    async def receive() -> dict[str, Any]:
        nonlocal requested
        if not requested:
            requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    sent: list[Mapping[str, Any]] = []

    async def send(message: Mapping[str, Any]) -> None:
        sent.append(message)

    try:
        await ASGIHandler()(scope, receive, send)
    finally:
        disconnected.set()
    status = next(message["status"] for message in sent if message["type"] == "http.response.start")
    body = b"".join(message.get("body", b"") for message in sent if message["type"] == "http.response.body")
    return status, body


def assert_started_before_the_view(before: int, html: str) -> None:
    at = at_of(html)
    assert before <= at < before + SLOW_SECONDS * 1000, (before, at)


@pytest.mark.spec(ONE_RENDER_PATH)
@pytest.mark.required("request start")
@pytest.mark.asyncio
async def test_request_start_through_the_asgi_handler() -> None:
    define_slow()
    before = now_ms()

    status, body = await asgi_get("/_live/f/probe.slow/")

    assert status == HTTPStatus.OK
    assert_started_before_the_view(before, body.decode())


@pytest.mark.spec(ONE_RENDER_PATH)
@pytest.mark.required("request start")
def test_request_start_through_client(client: Client) -> None:
    define_slow()
    before = now_ms()

    response = client.get("/_live/f/probe.slow/")

    assert response.status_code == HTTPStatus.OK
    assert_started_before_the_view(before, response.content.decode())


@pytest.mark.spec(ONE_RENDER_PATH)
@pytest.mark.required("request start")
@pytest.mark.asyncio
async def test_request_start_through_async_client(async_client: AsyncClient) -> None:
    define_slow()
    before = now_ms()

    response = await async_client.get("/_live/f/probe.slow/")

    assert response.status_code == HTTPStatus.OK
    assert_started_before_the_view(before, response.content.decode())


@pytest.mark.spec(ONE_RENDER_PATH)
@pytest.mark.required("request start")
@override_settings(MIDDLEWARE=[])
def test_request_start_without_middleware(client: Client) -> None:
    define_slow()
    before = now_ms()

    response = client.get("/_live/f/probe.slow/")

    assert response.status_code == HTTPStatus.OK
    assert_started_before_the_view(before, response.content.decode())


def slow_middleware(get_response: Any) -> Any:
    """A middleware that takes `SLOW_SECONDS` before the view."""

    def middleware(request: HttpRequest) -> Any:
        time.sleep(SLOW_SECONDS)
        return get_response(request)

    return middleware


@pytest.mark.spec(ONE_RENDER_PATH)
@pytest.mark.required("request start")
@override_settings(MIDDLEWARE=[f"{__name__}.slow_middleware"])
def test_request_start_is_before_the_middleware(client: Client) -> None:
    define()
    before = now_ms()

    response = client.get("/_live/f/probe.fragment/")

    assert response.status_code == HTTPStatus.OK
    assert_started_before_the_view(before, response.content.decode())


@pytest.mark.spec(ONE_RENDER_PATH)
@pytest.mark.required("request start")
@pytest.mark.asyncio
@override_settings(MIDDLEWARE=[f"{__name__}.slow_middleware"])
async def test_request_start_is_before_the_middleware_through_the_asgi_handler() -> None:
    define()
    before = now_ms()

    status, body = await asgi_get("/_live/f/probe.fragment/")

    assert status == HTTPStatus.OK
    assert_started_before_the_view(before, body.decode())


@pytest.mark.spec(ONE_RENDER_PATH)
@pytest.mark.required("request start")
@pytest.mark.asyncio
@override_settings(MIDDLEWARE=[f"{__name__}.slow_middleware"])
async def test_request_start_is_before_the_middleware_through_async_client(async_client: AsyncClient) -> None:
    define()
    before = now_ms()

    response = await async_client.get("/_live/f/probe.fragment/")

    assert response.status_code == HTTPStatus.OK
    assert_started_before_the_view(before, response.content.decode())


@pytest.mark.spec(ONE_RENDER_PATH)
@pytest.mark.parametrize("factory", [RequestFactory, AsyncRequestFactory])
def test_a_request_without_the_signal_is_stamped_at_its_first_render(factory: type[RequestFactory]) -> None:
    request: HttpRequest = factory().get("/")
    first, second = define("probe.first"), define("probe.second")
    before = now_ms()

    first_html = rendering.render_fragment(first(request))
    after = now_ms()
    time.sleep(0.02)
    second_html = rendering.render_fragment(second(request, "2"))

    assert before <= at_of(first_html) <= after
    assert at_of(second_html) == at_of(first_html)


# The refresh routes


@pytest.mark.spec(ONE_RENDER_PATH)
@pytest.mark.spec(REFRESH_VIEW)
@pytest.mark.parametrize("key", [None, "2"])
def test_the_refresh_routes_answer_with_the_wrapper(client: Client, rf: RequestFactory, key: str | None) -> None:
    probe = define(context=lambda self: {"extra": self.key}, template="probe_context.html", tag="li")
    url = "/_live/f/probe.fragment/" + (f"{key}/" if key else "")

    response = client.get(url)

    assert response.status_code == HTTPStatus.OK
    served = Wrapper(response.content.decode())
    expected = Wrapper(rendering.render_fragment(probe(rf.get(url), key)))
    assert served.tag == expected.tag == "li"
    assert served.inner == expected.inner == f"probe.fragment|{key}|{key}"
    assert {**served.attributes, "data-lf-at": None} == {**expected.attributes, "data-lf-at": None}


@pytest.mark.spec(REFRESH_VIEW)
def test_the_refresh_view_checks_name_and_key_before_fragment_code(client: Client) -> None:
    calls: list[str] = []

    def recorder(method: str, result: object) -> Any:
        def record(self: fragments.LiveFragment) -> object:
            calls.append(f"{self.name}.{method}")
            return result

        return record

    methods = ("refresh_on", "context", "version")
    results: tuple[object, ...] = ([], {}, None)
    for name, allowed in (("probe.public", True), ("probe.private", False)):
        define(
            name,
            key_type=int,
            allowed=recorder("allowed", allowed),
            **{method: recorder(method, result) for method, result in zip(methods, results, strict=True)},
        )

    assert client.get("/_live/f/probe.missing/").status_code == HTTPStatus.NOT_FOUND
    assert client.get("/_live/f/probe.public/abc/").status_code == HTTPStatus.NOT_FOUND
    assert client.get("/_live/f/probe.public/007/").status_code == HTTPStatus.NOT_FOUND
    assert calls == []

    assert client.get("/_live/f/probe.private/7/").status_code == HTTPStatus.FORBIDDEN
    assert calls == ["probe.private.allowed"]
