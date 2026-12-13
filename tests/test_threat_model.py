"""The threat model answers the spec's four attackers, cites evidence that exists, and is reviewed.

See docs/spec/security.md#attacks-and-expected-results: "a one-page threat model in
`docs/threat-model.md` states what a forged ref, a stolen session, a revoked user and a
crafted key can each achieve, and is reviewed by someone who did not write the stream or
the refresh view". Who wrote what is beyond a test; that a review is recorded is not.
"""

from __future__ import annotations

import datetime as dt
import re
from http import HTTPStatus
from pathlib import Path

import pytest
from asgiref.sync import sync_to_async
from django.test import AsyncClient
from django.test import Client

from tests.conformance import HEADING
from tests.conformance import LINK_TARGET
from tests.conformance import anchors
from tests.conformance import prose_lines
from tests.conformance import table_rows
from tests.project.testapp.models import Note
from tests.sse import StreamReader
from tests.sse import now_ms

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "docs" / "threat-model.md"
ATTACKS = "security.md#attacks-and-expected-results"
ATTACKERS = ("A forged ref", "A stolen session", "A revoked user", "A crafted key")
REVIEW = "Review"
REVIEW_COLUMNS = ("Date", "Reviewer", "What was checked", "Result")
CITED_TEST = re.compile(r"`(?P<name>test_\w+)`")

pytestmark = pytest.mark.spec(ATTACKS)


def _text() -> str:
    assert PAGE.is_file(), "docs/threat-model.md is missing"
    return PAGE.read_text(encoding="utf-8")


def _headings() -> list[str]:
    return [match["title"] for _, line in prose_lines(_text()) if (match := HEADING.fullmatch(line))]


def _defined_tests() -> set[str]:
    return {
        match[1]
        for path in (ROOT / "tests").rglob("test_*.py")
        for match in re.finditer(r"^(?:async )?def (test_\w+)\(", path.read_text(encoding="utf-8"), re.MULTILINE)
    }


def test_the_threat_model_answers_each_of_the_four_attackers() -> None:
    headings = _headings()

    assert [title for title in headings if title in ATTACKERS] == list(ATTACKERS)


def test_every_test_the_threat_model_cites_exists() -> None:
    cited = set(CITED_TEST.findall(_text()))

    assert cited, "the threat model cites no test"
    assert sorted(cited - _defined_tests()) == []


def test_every_link_in_the_threat_model_resolves() -> None:
    broken = []
    for _, line in prose_lines(_text()):
        for match in LINK_TARGET.finditer(line):
            target = match["target"]
            if target.startswith(("http://", "https://")):
                continue
            file, _, fragment = target.partition("#")
            path = (PAGE.parent / file).resolve() if file else PAGE
            if not path.is_file() or (fragment and fragment not in anchors(path.read_text(encoding="utf-8"))):
                broken.append(target)

    assert broken == []


def test_the_review_is_recorded() -> None:
    rows = list(table_rows(_text(), REVIEW))

    assert rows, "the Review section has no table row"
    for row in rows:
        assert len(row) == len(REVIEW_COLUMNS), row
        assert all(row), f"a Review row leaves a cell empty: {row}"
        dt.date.fromisoformat(row[0])


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_neither_view_sends_cors_headers() -> None:
    note = await sync_to_async(Note.objects.create)(title="shown")
    client = AsyncClient(headers={"Origin": "https://attacker.example"})
    response = await client.get(f"/_live/stream/?f=testapp.note:{note.pk}&since={now_ms()}")
    reader = StreamReader(response)
    try:
        await reader.frame()
    finally:
        await reader.close()
    fetched = await sync_to_async(Client(headers={"Origin": "https://attacker.example"}).get)(
        f"/_live/f/testapp.note/{note.pk}/"
    )

    assert response.status_code == fetched.status_code == HTTPStatus.OK
    assert b"shown" in fetched.content
    assert [name for name in [*response.headers, *fetched.headers] if name.lower().startswith("access-control-")] == []
