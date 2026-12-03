"""`{% live_fragments_js %}` and the client script it loads, as the server sees them.

See docs/spec/fragments.md#the-template-tags; the client's behaviour is in tests/browser/.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.contrib.staticfiles import finders
from django.template import Context
from django.template import Engine
from django.template import RequestContext
from django.template import Template
from django.template import TemplateSyntaxError
from django.test import override_settings
from django.urls import include
from django.urls import path

import django_live_fragments
from django_live_fragments import conf

if TYPE_CHECKING:
    from django.test import RequestFactory

TAGS = "fragments.md#the-template-tags"
CLIENT = Path(django_live_fragments.__file__).resolve().parent / "static" / "live_fragments" / "client.js"
SETTINGS = Path(__file__).resolve().parent.parent / "docs" / "spec" / "settings.md"

# For the test that the stream URL is reversed, not assumed.
urlpatterns = [path("elsewhere/", include("django_live_fragments.urls"))]


class Elements(HTMLParser):
    """Every start tag of a document, with its attributes, and the text between tags."""

    def __init__(self, html: str) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.text: list[str] = []
        self.feed(html)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))

    def handle_data(self, data: str) -> None:
        self.text.append(data)


def render(source: str = "{% live_fragments_js %}", context: dict[str, Any] | None = None) -> str:
    return Template("{% load live_fragments %}" + source).render(Context(context))


def script_tag(html: str) -> dict[str, str | None]:
    elements = Elements(html)
    assert [tag for tag, _ in elements.tags] == ["script"]
    assert "".join(elements.text) == ""
    assert html.strip().endswith("></script>")
    return elements.tags[0][1]


@pytest.mark.spec(TAGS)
@override_settings(LIVE_FRAGMENTS={"HEARTBEAT_SECONDS": 7.5})
def test_the_tag_renders_the_script_tag_and_its_configuration() -> None:
    assert script_tag(render()) == {
        "src": "/static/live_fragments/client.js",
        "defer": None,
        "data-lf-stream-url": "/_live/stream/",
        "data-lf-heartbeat": "7.5",
    }


@pytest.mark.spec(TAGS)
def test_the_heartbeat_is_the_default_without_a_setting() -> None:
    assert script_tag(render())["data-lf-heartbeat"] == "25"


@pytest.mark.spec(TAGS)
@override_settings(ROOT_URLCONF=__name__)
def test_the_stream_url_is_reversed_from_wherever_the_urls_are_included() -> None:
    assert script_tag(render())["data-lf-stream-url"] == "/elsewhere/stream/"


@pytest.mark.spec(TAGS)
@override_settings(STATIC_URL="/assets/")
def test_the_script_src_goes_through_static() -> None:
    assert script_tag(render())["src"] == "/assets/live_fragments/client.js"


# The one argument, `verify`


@pytest.mark.spec(TAGS)
def test_verify_is_off_by_default() -> None:
    assert "data-lf-verify" not in script_tag(render())


@pytest.mark.spec(TAGS)
def test_verify_true_adds_data_lf_verify() -> None:
    without = script_tag(render())

    assert script_tag(render("{% live_fragments_js verify=True %}")) == {**without, "data-lf-verify": None}


@pytest.mark.spec(TAGS)
def test_verify_false_renders_the_tag_without_it() -> None:
    assert render("{% live_fragments_js verify=False %}") == render()


@pytest.mark.spec(TAGS)
@pytest.mark.parametrize(
    ("source", "context"),
    [
        ("verify=flag", {"flag": True}),
        ("verify=user.is_staff", {"user": {"is_staff": True}}),
        ('verify=flag|default:"on"', {"flag": ""}),
    ],
)
def test_verify_is_on_when_its_expression_resolves_true(source: str, context: dict[str, Any]) -> None:
    rendered = render("{% live_fragments_js " + source + " %}", context)

    assert "data-lf-verify" in script_tag(rendered)


@pytest.mark.spec(TAGS)
@pytest.mark.parametrize(
    ("source", "context"),
    [
        ("verify=flag", {"flag": False}),
        ("verify=flag", {}),
        ("verify=user.is_staff", {"user": {"is_staff": False}}),
        ('verify=flag|default:""', {"flag": ""}),
    ],
)
def test_verify_is_off_when_its_expression_resolves_false(source: str, context: dict[str, Any]) -> None:
    rendered = render("{% live_fragments_js " + source + " %}", context)

    assert "data-lf-verify" not in script_tag(rendered)


@pytest.mark.spec(TAGS)
def test_request_user_is_staff_is_off_without_the_request_context_processor(rf: RequestFactory) -> None:
    source = "{% load live_fragments %}{% live_fragments_js verify=request.user.is_staff %}"
    libraries = {"live_fragments": "django_live_fragments.templatetags.live_fragments"}
    auth = "django.contrib.auth.context_processors.auth"
    request = rf.get("/")
    request.user = User(username="staff", is_staff=True)

    without = Engine(context_processors=[auth], libraries=libraries).from_string(source)
    with_it = Engine(
        context_processors=[auth, "django.template.context_processors.request"], libraries=libraries
    ).from_string(source)

    assert "data-lf-verify" not in script_tag(without.render(RequestContext(request)))
    assert "data-lf-verify" in script_tag(with_it.render(RequestContext(request)))


@pytest.mark.spec(TAGS)
@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ("True", "too many positional arguments"),
        ("verify=True True", "positional argument(s) after some keyword argument(s)"),
        ("other=True", "unexpected keyword argument 'other'"),
        ("verify=True other=True", "unexpected keyword argument 'other'"),
    ],
)
def test_verify_is_the_tags_only_argument_and_only_by_name(arguments: str, message: str) -> None:
    with pytest.raises(TemplateSyntaxError, match=re.escape(message)):
        Template("{% load live_fragments %}{% live_fragments_js " + arguments + " %}")


@pytest.mark.spec(TAGS)
def test_the_client_script_is_a_static_file_of_the_package() -> None:
    found = finders.find("live_fragments/client.js")

    assert found is not None
    assert Path(str(found)).resolve() == CLIENT
    assert CLIENT.stat().st_size > 0


@pytest.mark.spec("settings.md#module-constants")
def test_the_clients_url_budget_is_the_specs() -> None:
    row = re.search(r"^\| `URL_BUDGET` \| ([0-9,]+) bytes", SETTINGS.read_text(encoding="utf-8"), re.MULTILINE)
    constants = re.findall(r"^\s*const URL_BUDGET = ([0-9_]+);", CLIENT.read_text(encoding="utf-8"), re.MULTILINE)

    assert row is not None
    assert [constant.replace("_", "") for constant in constants] == [row[1].replace(",", "")]


@pytest.mark.spec("client.md#verify-mode")
def test_the_clients_verify_wait_and_bound_are_the_specs() -> None:
    """T, which a check waits, is acceptance.md's; `CATCH_UP_MARGIN` and `LIVENESS_INTERVAL`,
    which the healthy-stream bound adds to the heartbeat, are `conf.py`'s."""
    acceptance = (SETTINGS.parent / "acceptance.md").read_text(encoding="utf-8")
    t = re.search(r"within \*\*T = ([0-9]+) s\*\*", acceptance)
    script = CLIENT.read_text(encoding="utf-8")

    def constant(name: str) -> list[int]:
        found = re.findall(rf"^\s*const {name} = ([0-9_]+);", script, re.MULTILINE)
        return [int(value.replace("_", "")) for value in found]

    assert t is not None
    assert constant("T") == [int(t[1]) * 1000]
    assert constant("CATCH_UP_MARGIN") == [round(conf.CATCH_UP_MARGIN * 1000)]
    assert constant("LIVENESS_INTERVAL") == [round(conf.LIVENESS_INTERVAL * 1000)]
