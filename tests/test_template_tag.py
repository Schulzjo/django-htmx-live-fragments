"""`{% live_fragment %}`, seeding, and the first paint the refresh view must reproduce.

See docs/spec/fragments.md#the-template-tags and docs/spec/fragments.md#seeding.
"""

from __future__ import annotations

import functools
import re
import uuid
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

import django
import pytest
from django.contrib.auth.models import User
from django.template import TemplateSyntaxError
from django.template import engines
from django.template.base import Lexer
from django.template.base import TokenType
from django.test import Client
from django.test import override_settings
from django.utils import functional

import django_live_fragments
from django_live_fragments import LiveFragment
from django_live_fragments.fragments import fragment_class
from django_live_fragments.rendering import render_fragment
from tests.project.testapp.models import Room

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from django.test import RequestFactory

TAGS = "fragments.md#the-template-tags"
SEEDING = "fragments.md#seeding"
ONE_RENDER_PATH = "fragments.md#one-render-path"
REFS_AND_KEYS = "wire-format.md#refs-and-keys"
ATTACKS = "security.md#attacks-and-expected-results"

PROBE_TEMPLATES = {
    "probe.html": "{{ fragment.name }}|{{ key }}|{{ fragment.request.path }}",
    "probe_seed.html": "{{ fragment.thing }}",
    "probe_partial.html": "outside{% partialdef part %}<b>inside {{ key }}</b>{% endpartialdef %}",
}

PACKAGE_ROOT = Path(django_live_fragments.__file__).parent


def probe_settings(*context_processors: str) -> list[dict[str, Any]]:
    return [
        {
            "BACKEND": "django.template.backends.django.DjangoTemplates",
            "OPTIONS": {
                "context_processors": list(context_processors),
                "loaders": [("django.template.loaders.locmem.Loader", PROBE_TEMPLATES)],
            },
        },
    ]


@pytest.fixture
def probe_templates() -> Iterator[None]:
    with override_settings(TEMPLATES=probe_settings("django.template.context_processors.request")):
        yield


def render(source: str, context: dict[str, Any] | None = None, request: Any = None) -> str:
    """Load `source`, then render it: an error at load fails here, outside any `raises`."""
    template = engines["django"].from_string("{% load live_fragments %}" + source)
    return template.render(context or {}, request)


def load(source: str) -> Any:
    return engines["django"].from_string("{% load live_fragments %}" + source)


# The probes: registered in an isolated registry, rendered from the probe templates.


@pytest.fixture
def probes(registry: None, probe_templates: None) -> None:
    class Probe(LiveFragment):
        name = "probe.fragment"
        template = "probe.html"

        def allowed(self) -> bool:
            return True

    class Other(Probe):
        name = "probe.other"

    class Private(Probe):
        name = "probe.private"

        def allowed(self) -> bool:
            return False


# Every argument, resolved when the tag renders


@pytest.mark.spec(TAGS)
@pytest.mark.usefixtures("probes")
def test_every_argument_is_resolved_when_the_tag_renders(rf: RequestFactory) -> None:
    template = load("{% live_fragment fragment_name key=obj.pk %}")

    first = template.render({"fragment_name": "probe.fragment", "obj": {"pk": 2}}, rf.get("/one/"))
    second = template.render({"fragment_name": "probe.other", "obj": {"pk": "x-3"}}, rf.get("/two/"))

    assert ">probe.fragment|2|/one/<" in first
    assert ">probe.other|x-3|/two/<" in second


@pytest.mark.spec(TAGS)
@pytest.mark.spec(ONE_RENDER_PATH)
@pytest.mark.usefixtures("probes")
def test_the_tag_renders_through_render_fragment(rf: RequestFactory) -> None:
    request = rf.get("/a/page/")

    rendered = render('{% live_fragment "probe.fragment" key="2" %}', request=request)

    cls = fragment_class("probe.fragment")
    assert cls is not None
    assert rendered == render_fragment(cls(request, "2"))
    assert ">probe.fragment|2|/a/page/<" in rendered


@pytest.mark.spec(TAGS)
@pytest.mark.usefixtures("registry")
def test_the_tag_needs_no_context_processor(rf: RequestFactory) -> None:
    class Probe(LiveFragment):
        name = "probe.fragment"
        template = "probe.html"

        def allowed(self) -> bool:
            return True

    with override_settings(TEMPLATES=probe_settings()):
        rendered = render('{% live_fragment "probe.fragment" key="2" %}', request=rf.get("/bare/"))

    assert ">probe.fragment|2|/bare/<" in rendered


@pytest.mark.spec(TAGS)
@pytest.mark.usefixtures("probes")
def test_nothing_renders_when_allowed_is_false(rf: RequestFactory) -> None:
    rendered = render('[{% live_fragment "probe.private" key="2" %}]', request=rf.get("/"))

    assert rendered == "[]"


# What raises, when the tag renders and never when it loads


@pytest.mark.spec(TAGS)
@pytest.mark.usefixtures("probes")
def test_a_template_without_a_request_raises_naming_the_fix() -> None:
    template = load('{% live_fragment "probe.fragment" key="2" %}')

    with pytest.raises(TemplateSyntaxError, match=r"render\(request"):
        template.render({})


@pytest.mark.spec(TAGS)
@pytest.mark.usefixtures("probes")
def test_an_unknown_name_raises_at_render(rf: RequestFactory) -> None:
    template = load('{% live_fragment "probe.missing" key="2" %}')

    with pytest.raises(TemplateSyntaxError, match=r"probe\.missing"):
        template.render({}, rf.get("/"))


@pytest.mark.spec(TAGS)
@pytest.mark.spec(REFS_AND_KEYS)
@pytest.mark.usefixtures("probes")
@pytest.mark.parametrize(
    "source",
    [
        '{% live_fragment "probe.fragment" key=None %}',
        '{% live_fragment "probe.fragment" key="" %}',
        '{% live_fragment "probe.fragment" key="a/b" %}',
        '{% live_fragment "probe.fragment" key="a:b" %}',
        '{% live_fragment "probe.fragment" key=long %}',
        # Never normalised: stripped, each would be the well-formed key 7.
        '{% live_fragment "probe.fragment" key=leading %}',
        '{% live_fragment "probe.fragment" key=trailing %}',
        '{% live_fragment "probe.fragment" key=newline %}',
        # A mistyped variable resolves to "", and an unsaved object's pk to None.
        '{% live_fragment "probe.fragment" key=missing.pk %}',
        '{% live_fragment "probe.fragment" key=unsaved.pk %}',
    ],
)
def test_a_malformed_key_raises_at_render(rf: RequestFactory, source: str) -> None:
    template = load(source)

    with pytest.raises(TemplateSyntaxError, match=r"probe\.fragment"):
        template.render(
            {"long": "1" * 65, "leading": " 7", "trailing": "7 ", "newline": "7\n", "unsaved": {"pk": None}},
            rf.get("/"),
        )


@pytest.mark.spec(TAGS)
@pytest.mark.spec(REFS_AND_KEYS)
@pytest.mark.usefixtures("probes")
def test_a_keyed_fragment_without_its_key_raises_at_render(rf: RequestFactory) -> None:
    class Keyed(LiveFragment):
        name = "probe.keyed"
        template = "probe.html"
        key_type = str

        def allowed(self) -> bool:
            return True

    template = load('{% live_fragment "probe.keyed" %}')

    with pytest.raises(TemplateSyntaxError, match=r"'probe\.keyed' sets key_type, so it needs key="):
        template.render({}, rf.get("/"))
    assert 'data-lf-key="2"' in render('{% live_fragment "probe.keyed" key="2" %}', request=rf.get("/"))


@pytest.mark.spec(TAGS)
@pytest.mark.spec(REFS_AND_KEYS)
@pytest.mark.usefixtures("probes")
@pytest.mark.parametrize(("value", "key"), [(0, "0"), ("Ab-C", "Ab-C")])
def test_the_key_is_str_of_the_value_never_normalised(rf: RequestFactory, value: object, key: str) -> None:
    rendered = render('{% live_fragment "probe.fragment" key=pk %}', {"pk": value}, rf.get("/"))

    assert f'data-lf-key="{key}"' in rendered
    assert f">probe.fragment|{key}|/<" in rendered


@pytest.fixture
def room_7(rf: RequestFactory) -> Any:
    """Room 7, and a request of one of its members: 007 and an upper-case UUID would find it."""
    alice = User.objects.create_user("alice")
    room = Room.objects.create(pk=7, name="room 7", uuid=uuid.UUID("0123abcd-0000-4000-8000-00000000abcd"))
    room.members.add(alice)
    request = rf.get("/")
    request.user = alice
    return room, request


def key_of(room: Room, key: str) -> str:
    return {"lower": str(room.uuid), "UPPER": str(room.uuid).upper()}.get(key, key)


@pytest.mark.spec(TAGS)
@pytest.mark.spec(REFS_AND_KEYS)
@pytest.mark.django_db
@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("testapp.room", "abc"),
        ("testapp.room", "007"),
        ("testapp.room", "1_000"),
        ("testapp.room_by_uuid", "UPPER"),
    ],
)
def test_a_key_of_the_wrong_type_raises(room_7: Any, name: str, key: str) -> None:
    # The tag's half of `key type`.
    room, request = room_7
    key = key_of(room, key)
    template = load("{% live_fragment name key=key %}")

    with pytest.raises(TemplateSyntaxError, match=re.escape(key)):
        template.render({"name": name, "key": key}, request)


@pytest.mark.spec(TAGS)
@pytest.mark.spec(REFS_AND_KEYS)
@pytest.mark.django_db
@pytest.mark.parametrize(("name", "key"), [("testapp.room", "7"), ("testapp.room_by_uuid", "lower")])
def test_a_key_of_the_right_type_renders(room_7: Any, name: str, key: str) -> None:
    room, request = room_7

    rendered = load("{% live_fragment name key=key %}").render({"name": name, "key": key_of(room, key)}, request)

    assert "room 7" in rendered


# Seeding


@pytest.mark.spec(SEEDING)
@pytest.mark.usefixtures("registry", "probe_templates")
@pytest.mark.parametrize("decorator", [functools.cached_property, functional.cached_property])
@pytest.mark.parametrize("declared_on", ["the class", "a base"])
def test_a_seed_is_set_before_allowed_and_shadows_the_property(
    rf: RequestFactory, decorator: Callable[[Callable[[Any], str]], Any], declared_on: str
) -> None:
    class Base(LiveFragment):
        template = "probe_seed.html"

        def allowed(self) -> bool:
            # Seeding comes first: the property's own lookup never runs.
            return bool(self.thing == "seeded")

        @decorator
        def thing(self) -> str:
            pytest.fail("the seed doesn't shadow the property")

    if declared_on == "a base":

        class Probe(Base):
            name = "probe.seeded"

    else:

        class Probe(Base):  # type: ignore[no-redef]
            name = "probe.seeded"

            @decorator
            def thing(self) -> str:
                pytest.fail("the seed doesn't shadow the property")

    rendered = render('{% live_fragment "probe.seeded" thing=value %}', {"value": "seeded"}, rf.get("/"))

    assert ">seeded<" in rendered


@pytest.mark.spec(TAGS)
@pytest.mark.spec(SEEDING)
@pytest.mark.usefixtures("registry", "probe_templates")
def test_each_render_resolves_its_own_seed(rf: RequestFactory) -> None:
    class Probe(LiveFragment):
        name = "probe.seeded"
        template = "probe_seed.html"

        def allowed(self) -> bool:
            return True

        @functools.cached_property
        def thing(self) -> str:
            return "unseeded"

    source = '{% for value in values %}{% live_fragment "probe.seeded" thing=value %}{% endfor %}'
    rendered = render(source, {"values": ["one", "two"]}, rf.get("/"))

    assert ">one<" in rendered
    assert ">two<" in rendered


@pytest.mark.spec(SEEDING)
@pytest.mark.usefixtures("registry", "probe_templates")
def test_a_cached_property_over_a_plain_attribute_of_a_base_is_a_seed(rf: RequestFactory) -> None:
    # The first definition in the MRO decides, as attribute lookup does.
    class Base(LiveFragment):
        template = "probe_seed.html"
        thing: Any = None

        def allowed(self) -> bool:
            return True

    class Probe(Base):
        name = "probe.seeded"

        @functools.cached_property
        def thing(self) -> str:
            return "unseeded"

    rendered = render('{% live_fragment "probe.seeded" thing=value %}', {"value": "seeded"}, rf.get("/"))

    assert ">seeded<" in rendered


@pytest.mark.spec(SEEDING)
@pytest.mark.usefixtures("probes")
def test_a_seed_that_isnt_a_cached_property_raises_even_when_allowed_is_false(rf: RequestFactory) -> None:
    template = load('{% live_fragment "probe.private" thnig=value %}')

    with pytest.raises(TemplateSyntaxError, match="thnig"):
        template.render({"value": "seeded"}, rf.get("/"))


@pytest.mark.spec(SEEDING)
@pytest.mark.usefixtures("registry", "probe_templates")
@pytest.mark.parametrize("seed", ["thnig", "plain", "prop", "method", "overridden", "request"])
def test_a_seed_that_isnt_a_cached_property_raises(rf: RequestFactory, seed: str) -> None:
    class Base(LiveFragment):
        template = "probe_seed.html"

        @functools.cached_property
        def overridden(self) -> str:
            return "base"

    class Probe(Base):
        name = "probe.seeded"
        plain = "plain"
        overridden = "plain"

        def allowed(self) -> bool:
            return True

        @functools.cached_property
        def thing(self) -> str:
            return "thing"

        @property
        def prop(self) -> str:
            return "prop"

        def method(self) -> str:
            return "method"

    template = load(f'{{% live_fragment "probe.seeded" {seed}=value %}}')

    with pytest.raises(TemplateSyntaxError, match=seed):
        template.render({"value": "seeded"}, rf.get("/"))


# Template partials


@pytest.mark.spec(TAGS)
@pytest.mark.skipif(django.VERSION < (6, 0), reason="template partials arrive in Django 6.0")
@pytest.mark.usefixtures("registry", "probe_templates")
def test_a_template_partial_renders(rf: RequestFactory) -> None:
    class Probe(LiveFragment):
        name = "probe.partial"
        template = "probe_partial.html#part"

        def allowed(self) -> bool:
            return True

    rendered = render('{% live_fragment "probe.partial" key="2" %}', request=rf.get("/"))

    assert "<b>inside 2</b>" in rendered
    assert "outside" not in rendered


# The test project: first paint against the refresh view


@pytest.fixture
def alice() -> User:
    return User.objects.create_user("alice")


@pytest.fixture
def alices_room(alice: User) -> Room:
    room = Room.objects.create(name="alice's room")
    room.members.add(alice)
    return room


def client_of(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def without_at_and_token(html: str) -> str:
    html = re.sub(r'data-lf-at="\d+"', 'data-lf-at=""', html)
    return re.sub(r'name="csrfmiddlewaretoken" value="[^"]+"', 'name="csrfmiddlewaretoken" value=""', html)


@pytest.mark.required("first paint equals refresh output")
@pytest.mark.spec(ONE_RENDER_PATH)
@pytest.mark.django_db
def test_first_paint_equals_refresh_output(alice: User, alices_room: Room) -> None:
    client = client_of(alice)

    page = client.get(f"/rooms/{alices_room.pk}/").content.decode().strip()
    refresh = client.get(f"/_live/f/testapp.room/{alices_room.pk}/").content.decode()

    assert page != refresh, "the at stamp and the masked token differ between two requests"
    assert without_at_and_token(page) == without_at_and_token(refresh)
    assert "alice&#x27;s room" in page
    assert 'name="csrfmiddlewaretoken"' in page


@pytest.mark.spec(ATTACKS)
@pytest.mark.spec(SEEDING)
@pytest.mark.django_db
def test_an_unscoped_seed_renders_once_and_its_refresh_is_a_403(alices_room: Room) -> None:
    bob = client_of(User.objects.create_user("bob"))

    page = bob.get(f"/rooms/{alices_room.pk}/unscoped/")
    refresh = bob.get(f"/_live/f/testapp.room/{alices_room.pk}/")

    # The package can't tell the seed came from an unscoped query: the page shows the room.
    assert page.status_code == HTTPStatus.OK
    assert "alice&#x27;s room" in page.content.decode()
    # The refresh view builds the fragment from the key alone, so the scoped lookup refuses.
    assert refresh.status_code == HTTPStatus.FORBIDDEN
    assert refresh.headers.get("LF-Response") == "1"
    assert bob.get(f"/rooms/{alices_room.pk}/").status_code == HTTPStatus.NOT_FOUND


# Template comments: AGENTS.md's convention, for every template the package ships


def comment_problems(text: str) -> list[str]:
    """A `{# … #}` across lines and a `{% comment %}` never closed: both render as text."""
    problems = []
    tokens = Lexer(text).tokenize()
    for index, token in enumerate(tokens):
        if token.token_type is TokenType.TEXT and "{#" in token.contents:
            problems.append(f"line {token.lineno}: a {{# … #}} comment across lines")
        if token.token_type is TokenType.BLOCK and token.contents.split()[:1] == ["comment"]:
            rest = tokens[index + 1 :]
            if not any(t.token_type is TokenType.BLOCK and t.contents == "endcomment" for t in rest):
                problems.append(f"line {token.lineno}: a {{% comment %}} never closed")
    return problems


def test_the_comment_check_finds_both_forms() -> None:
    assert comment_problems("a{# one\ntwo #}b") != []
    assert comment_problems("a{% comment %}never closed") != []
    assert comment_problems('a{# one line #}b{% comment "why" %}\nx\n{% endcomment %}') == []


@pytest.mark.required("template comments")
def test_no_package_template_has_a_comment_that_renders_as_text() -> None:
    templates = [
        path
        for path in PACKAGE_ROOT.rglob("*")
        if path.is_file() and "templates" in path.relative_to(PACKAGE_ROOT).parts
    ]

    problems = [
        f"{path.relative_to(PACKAGE_ROOT)}: {problem}"
        for path in templates
        for problem in comment_problems(path.read_text(encoding="utf-8"))
    ]

    assert problems == []
