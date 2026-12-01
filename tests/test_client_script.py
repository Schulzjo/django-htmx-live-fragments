"""`{% live_fragments_js %}` and the client script it loads, as the server sees them.

See docs/spec/fragments.md#the-template-tags; the client's behaviour is in tests/browser/.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

import pytest
from django.contrib.staticfiles import finders
from django.template import Context
from django.template import Template
from django.test import override_settings
from django.urls import include
from django.urls import path

import django_live_fragments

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


def render(source: str = "{% live_fragments_js %}") -> str:
    return Template("{% load live_fragments %}" + source).render(Context())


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
