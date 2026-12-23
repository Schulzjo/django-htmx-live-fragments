"""The refresh view's answers, against the test project's rooms, which only members see.

See docs/spec/fragments.md#the-refresh-view and docs/spec/security.md.
"""

from __future__ import annotations

import logging
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any
from typing import ClassVar
from typing import cast

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.test import override_settings

from django_live_fragments import fragments
from django_live_fragments.testing import isolated_registry
from tests.project.testapp.models import Note
from tests.project.testapp.models import Room

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from django.http.response import HttpResponseBase

REFRESH_VIEW = "fragments.md#the-refresh-view"
ATTACKS = "security.md#attacks-and-expected-results"
TRUST_MODEL = "security.md#trust-model"
REFS_AND_KEYS = "wire-format.md#refs-and-keys"

pytestmark = pytest.mark.django_db

# Every directive Django's never_cache sets.
NEVER_CACHE = {"max-age=0", "no-cache", "no-store", "must-revalidate", "private"}


@pytest.fixture
def alice() -> User:
    return User.objects.create_user("alice")


@pytest.fixture
def bob() -> User:
    return User.objects.create_user("bob")


@pytest.fixture
def alices_room(alice: User) -> Room:
    room = Room.objects.create(name="alice's room")
    room.members.add(alice)
    return room


@pytest.fixture
def bobs_room(bob: User) -> Room:
    room = Room.objects.create(name="bob's room")
    room.members.add(bob)
    return room


@pytest.fixture
def as_alice(alice: User) -> Client:
    client = Client()
    client.force_login(alice)
    return client


def by_pk(room: Room) -> str:
    return f"/_live/f/testapp.room/{room.pk}/"


def by_uuid(room: Room) -> str:
    return f"/_live/f/testapp.room_by_uuid/{room.uuid}/"


def is_marked(response: HttpResponseBase) -> bool:
    return response.headers.get("LF-Response") == "1"


def errors(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]


# The table


@pytest.mark.spec(REFRESH_VIEW)
@pytest.mark.parametrize("url_of", [by_pk, by_uuid])
def test_a_members_room_is_a_marked_200(as_alice: Client, alices_room: Room, url_of: Any) -> None:
    response = as_alice.get(url_of(alices_room))

    assert response.status_code == HTTPStatus.OK
    assert is_marked(response)
    assert "alice&#x27;s room" in response.content.decode()
    assert response.content.decode().startswith('<div data-lf-fragment="testapp.room')


@pytest.mark.spec(REFRESH_VIEW)
@pytest.mark.spec(ATTACKS)
@pytest.mark.parametrize("url_of", [by_pk, by_uuid])
def test_a_room_of_someone_else_is_a_marked_403(
    as_alice: Client, alices_room: Room, bobs_room: Room, url_of: Any
) -> None:
    # Alice is in a room of her own, so a lookup that ignores the key would find it.
    response = as_alice.get(url_of(bobs_room))

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert is_marked(response)
    assert response.content == b""


@pytest.mark.spec(REFRESH_VIEW)
@pytest.mark.spec(ATTACKS)
@pytest.mark.spec(REFS_AND_KEYS)
@pytest.mark.parametrize(
    "url",
    [
        "/_live/f/testapp.missing/",
        "/_live/f/testapp.missing/1/",
        "/_live/f/TestApp.Room/1/",
        "/_live/f/testapp.room/1:2/",
        "/_live/f/testapp.room/" + "1" * 65 + "/",
    ],
)
def test_unknown_name_and_malformed_key_are_a_marked_404(as_alice: Client, url: str) -> None:
    response = as_alice.get(url)

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert is_marked(response)
    assert response.content == b""


@pytest.mark.spec(ATTACKS)
@pytest.mark.spec(REFS_AND_KEYS)
@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("testapp.room", "abc"),
        ("testapp.room", "007"),
        ("testapp.room", "1_000"),
        ("testapp.room_by_uuid", "abc"),
        ("testapp.room_by_uuid", "UPPER"),
    ],
)
def test_a_key_of_the_wrong_type_is_a_404_without_an_error(
    alice: User, as_alice: Client, caplog: pytest.LogCaptureFixture, name: str, key: str
) -> None:
    # Past the check, abc makes either lookup raise, and 007 and the upper-case UUID find room 7.
    room = Room.objects.create(pk=7, name="room 7")
    room.members.add(alice)
    if key == "UPPER":
        key = str(room.uuid).upper()
    as_alice.raise_request_exception = False

    response = as_alice.get(f"/_live/f/{name}/{key}/")

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert is_marked(response)
    assert errors(caplog) == []


@pytest.mark.spec(ATTACKS)
@pytest.mark.spec(REFS_AND_KEYS)
@pytest.mark.parametrize("name", ["testapp.room", "testapp.room_by_uuid"])
def test_a_keyed_url_without_its_key_is_a_marked_404(
    as_alice: Client, alices_room: Room, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    as_alice.raise_request_exception = False

    response = as_alice.get(f"/_live/f/{name}/")

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert is_marked(response)
    assert errors(caplog) == []


@pytest.mark.spec(ATTACKS)
@pytest.mark.spec(REFS_AND_KEYS)
def test_a_missing_key_runs_none_of_the_fragments_code(registry: None) -> None:
    ran: list[str] = []

    def record_key_type(key: str) -> str:
        ran.append("key_type")
        return key

    class Recording(fragments.LiveFragment):
        name = "probe.recording"
        template = "testapp/_note.html"

        key_type: ClassVar[Callable[[str], object]] = staticmethod(record_key_type)

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            ran.append("__init__")
            super().__init__(*args, **kwargs)

        def allowed(self) -> bool:
            ran.append("allowed")
            return False

    without_key = Client().get("/_live/f/probe.recording/")
    ran_without_key = list(ran)
    with_key = Client().get("/_live/f/probe.recording/k/")

    assert without_key.status_code == HTTPStatus.NOT_FOUND
    assert is_marked(without_key)
    assert ran_without_key == []
    # The same fragment does run, and record, for a key.
    assert with_key.status_code == HTTPStatus.FORBIDDEN
    assert ran == ["key_type", "__init__", "allowed"]


@pytest.mark.spec(ATTACKS)
@pytest.mark.parametrize("key", ["a/b", "a%2Fb", ""])
def test_a_key_the_url_pattern_cant_match_is_djangos_unmarked_404(as_alice: Client, key: str) -> None:
    # Django's resolver answers these; no rendered page can produce such a URL.
    response = as_alice.get(f"/_live/f/testapp.room/{key}/")

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert not is_marked(response)


@pytest.fixture
def failing_fragments() -> Iterator[None]:
    """`probe.raises`, whose `allowed()` raises, and `probe.bad_key_type`, whose `key_type` does."""

    def raise_lookup_error(value: object) -> object:
        raise LookupError(value)

    def raise_runtime_error(self: object) -> bool:
        raise RuntimeError

    with isolated_registry():
        for name, attrs in (
            ("probe.raises", {"allowed": raise_runtime_error}),
            ("probe.bad_key_type", {"allowed": lambda self: True, "key_type": raise_lookup_error}),
        ):
            namespace = {"name": name, "template": "testapp/_note.html", **attrs}
            cast("type[fragments.LiveFragment]", type("Probe", (fragments.LiveFragment,), namespace))
        yield


@pytest.mark.spec(REFRESH_VIEW)
@pytest.mark.spec(REFS_AND_KEYS)
@pytest.mark.usefixtures("failing_fragments")
@pytest.mark.parametrize("url", ["/_live/f/probe.raises/", "/_live/f/probe.bad_key_type/1/"])
def test_a_failure_of_the_view_is_unmarked(url: str) -> None:
    response = Client(raise_request_exception=False).get(url)

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert not is_marked(response)


@pytest.mark.spec(REFRESH_VIEW)
@pytest.mark.spec(REFS_AND_KEYS)
@pytest.mark.usefixtures("failing_fragments")
@pytest.mark.parametrize(
    ("url", "exception"),
    [("/_live/f/probe.raises/", RuntimeError), ("/_live/f/probe.bad_key_type/1/", LookupError)],
)
def test_an_exception_of_fragment_code_propagates(url: str, exception: type[Exception]) -> None:
    # Django's handler, not the view, answers it: with its 500 page and an ERROR line.
    with pytest.raises(exception):
        Client().get(url)


@pytest.mark.spec(REFRESH_VIEW)
@pytest.mark.parametrize(
    ("url", "status"),
    [("/_live/f/testapp.room/1/", HTTPStatus.FORBIDDEN), ("/_live/f/testapp.note/1/", HTTPStatus.OK)],
)
def test_the_view_never_redirects(url: str, status: HTTPStatus) -> None:
    Note.objects.create(pk=1, title="a public note")
    Room.objects.create(pk=1, name="a private room")
    middleware = [
        "django.contrib.sessions.middleware.SessionMiddleware",
        "django.contrib.auth.middleware.AuthenticationMiddleware",
        "django.contrib.auth.middleware.LoginRequiredMiddleware",
    ]

    with override_settings(MIDDLEWARE=middleware):
        response = Client().get(url)

    assert response.status_code == status
    assert is_marked(response)


@pytest.mark.spec(REFRESH_VIEW)
def test_every_answer_is_never_cached(as_alice: Client, alices_room: Room, bobs_room: Room) -> None:
    for url in (by_pk(alices_room), by_pk(bobs_room), "/_live/f/testapp.missing/"):
        response = as_alice.get(url)

        assert is_marked(response), url
        assert set(response.headers["Cache-Control"].split(", ")) == NEVER_CACHE, url


@pytest.mark.spec(TRUST_MODEL)
@pytest.mark.parametrize("path_key", ["missing", "bobs"])
def test_the_key_comes_only_from_the_path(as_alice: Client, alices_room: Room, bobs_room: Room, path_key: str) -> None:
    # Alice's own key, from anywhere else, would answer 200.
    url, expected = {
        "missing": ("/_live/f/testapp.room/", HTTPStatus.NOT_FOUND),
        "bobs": (by_pk(bobs_room), HTTPStatus.FORBIDDEN),
    }[path_key]

    response = as_alice.get(url, {"key": alices_room.pk}, headers={"Last-Event-ID": str(alices_room.pk)})

    assert response.status_code == expected


@pytest.mark.spec(TRUST_MODEL)
def test_the_name_comes_only_from_the_path(as_alice: Client, alices_room: Room) -> None:
    as_alice.cookies["name"] = "testapp.room"
    response = as_alice.get(
        f"/_live/f/testapp.missing/{alices_room.pk}/",
        {"name": "testapp.room"},
        headers={"HX-Trigger-Name": "testapp.room", "LF-Fragment": "testapp.room"},
    )

    assert response.status_code == HTTPStatus.NOT_FOUND


@pytest.mark.spec(TRUST_MODEL)
@pytest.mark.spec(ATTACKS)
def test_revoked_access_is_a_marked_403_at_the_next_refresh(alice: User, as_alice: Client, alices_room: Room) -> None:
    assert as_alice.get(by_pk(alices_room)).status_code == HTTPStatus.OK

    alices_room.members.remove(alice)
    response = as_alice.get(by_pk(alices_room))

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert is_marked(response)
