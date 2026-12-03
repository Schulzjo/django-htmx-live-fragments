"""The oracle's server side: every fragment of the test project defines `version()`, and the
test project's versions endpoint gives each ref's version as the database has it now, which
browser tests compare with what a page shows (docs/spec/acceptance.md#the-freshness-invariant).
"""

from __future__ import annotations

import json
import re
import uuid
from http import HTTPStatus
from urllib.parse import urlencode

import pytest
from django.contrib.auth.models import Permission
from django.contrib.auth.models import User
from django.test import Client

from django_live_fragments import LiveFragment
from django_live_fragments.fragments import registry
from tests.browser import oracle
from tests.project.testapp.models import Note
from tests.project.testapp.models import Room
from tests.project.testapp.models import Sale
from tests.test_client_script import CLIENT

INVARIANT = "acceptance.md#the-freshness-invariant"
# The test project registers more fragments than this: the scan below reaches them.
MANY = 10

pytestmark = pytest.mark.django_db


def versions(client: Client, *refs: str) -> dict[str, dict[str, object]]:
    response = client.get("/oracle/versions/?" + urlencode([("f", ref) for ref in refs]))
    assert response.status_code == HTTPStatus.OK
    found: dict[str, dict[str, object]] = json.loads(response.content)
    return found


@pytest.mark.spec(INVARIANT)
def test_every_fragment_of_the_test_project_defines_version() -> None:
    project = {name: cls for name, cls in registry.items() if cls.__module__.startswith("tests.project.")}

    assert len(project) >= MANY
    assert {name for name, cls in project.items() if cls.version is LiveFragment.version} == set()


@pytest.mark.spec(INVARIANT)
def test_the_versions_endpoint_gives_each_refs_version_from_the_database() -> None:
    alice = User.objects.create_user("alice")
    note = Note.objects.create(title="before")
    room = Room.objects.create(name="kitchen")
    room.members.add(alice)
    client = Client()
    client.force_login(alice)
    # Probes' versions live in the process: keys of their own.
    probe, other = uuid.uuid4().hex, uuid.uuid4().hex
    assert client.post(f"/probes/{probe}/version/", {"version": "v7"}).status_code == HTTPStatus.OK
    refs = (
        f"testapp.note:{note.pk}",
        f"testapp.note_form:{note.pk}",
        f"testapp.note_board:{note.pk}",
        f"testapp.room:{room.pk}",
        f"testapp.room_by_uuid:{room.uuid}",
        f"testapp.probe:{probe}",
        f"testapp.probe:{other}",
    )
    before = versions(client, *refs)
    # Writes that publish nothing: the endpoint reads the database, not a render.
    Note.objects.filter(pk=note.pk).update(title="after")
    Room.objects.filter(pk=room.pk).update(name="pantry")

    after = versions(client, *refs)

    assert before == {
        "versions": {
            f"testapp.note:{note.pk}": "before",
            f"testapp.note_form:{note.pk}": "before",
            f"testapp.note_board:{note.pk}": str(note.pk),
            f"testapp.room:{room.pk}": "kitchen",
            f"testapp.room_by_uuid:{room.uuid}": "kitchen",
            f"testapp.probe:{probe}": "v7",
            f"testapp.probe:{other}": None,
        },
        "gone": {},
    }
    assert after["versions"][f"testapp.note:{note.pk}"] == "after"
    assert after["versions"][f"testapp.note_form:{note.pk}"] == "after"
    assert after["versions"][f"testapp.room:{room.pk}"] == "pantry"
    assert after["gone"] == {}


@pytest.mark.spec(INVARIANT)
def test_a_sales_charts_version_changes_with_each_sale() -> None:
    user = User.objects.create_user("sales")
    user.user_permissions.add(Permission.objects.get(content_type__app_label="testapp", codename="view_sale"))
    client = Client()
    client.force_login(user)
    refs = ("testapp.sales_a:q1", "testapp.sales_b:q1")
    Sale.objects.create(report="q1", total=3)
    first = versions(client, *refs)["versions"]
    Sale.objects.create(report="q1", total=3)
    second = versions(client, *refs)["versions"]
    Sale.objects.create(report="q2", total=4)
    third = versions(client, *refs)["versions"]

    assert first["testapp.sales_a:q1"] == first["testapp.sales_b:q1"]
    assert first["testapp.sales_a:q1"] != second["testapp.sales_a:q1"]
    assert second == third


@pytest.mark.spec(INVARIANT)
def test_the_versions_endpoint_names_refs_the_request_may_not_see_as_gone() -> None:
    alice = User.objects.create_user("alice")
    room = Room.objects.create(name="kitchen")
    client = Client()
    client.force_login(alice)

    found = versions(client, f"testapp.room:{room.pk}", "testapp.nothing:1", "testapp.room:abc", "testapp.note:1")

    assert found == {
        "versions": {},
        "gone": {
            f"testapp.room:{room.pk}": HTTPStatus.FORBIDDEN,
            "testapp.nothing:1": HTTPStatus.NOT_FOUND,
            "testapp.room:abc": HTTPStatus.NOT_FOUND,
            "testapp.note:1": HTTPStatus.FORBIDDEN,
        },
    }


def test_the_oracles_url_budget_is_the_clients() -> None:
    # The oracle leaves out what the client would, which it computes with the client's budget.
    found = re.search(r"const URL_BUDGET = (\d+);", CLIENT.read_text())

    assert found is not None
    assert int(found[1]) == oracle.URL_BUDGET
