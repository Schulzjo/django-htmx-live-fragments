"""Every setting, check, event name and URL the spec names appears in the reference docs.

Each name is read from the spec, not listed here, so a name the spec adds fails these
tests until `docs/reference.md` documents it, and one the spec removes fails them until
the reference drops it.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from django.urls import Resolver404
from django.urls import resolve

from tests.conformance import FENCE
from tests.conformance import LINK_TARGET
from tests.conformance import anchors
from tests.conformance import prose_lines
from tests.conformance import table_rows

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "docs" / "reference.md"
SPEC = ROOT / "docs" / "spec"

DOCUMENTED = "acceptance.md#packaging-and-documentation"

CHECK_ID = re.compile(r"django_live_fragments\.[EW][0-9]{3}")
CODE_SPAN = re.compile(r"`[^`\n]+`")
SSE_EVENT = re.compile(r"(?<![\w-])event: (?P<name>[a-z][a-z-]*)")
# A whole name, every segment: `lf:last:<h>`, not `lf:last`; a glob (`lf:last:*`) is no name.
LF_NAME = re.compile(r"(?<![\w-])lf:(?P<name>(?:[a-z][a-z-]*:)*(?:[a-z][a-z-]*|<\w+>))(?![\w:*-])")
URL = re.compile(r"/_live/[^\s`)\"'?]*")
QUERY_PARAMETER = re.compile(r"[?&\[](?P<name>[a-z]+)=")
ROUTE_PARAMETER = re.compile(r"<\w+:(?P<name>\w+)>")
NAME_CELL = re.compile(r"`(?P<name>[^`]+)`")
MOUNT = "/_live"

# What the spec names today: an extractor that finds fewer has stopped reading it.
AT_LEAST = {"settings": 4, "checks": 4, "stream events": 5, "lf names": 5, "routes": 3}


def _page() -> str:
    assert PAGE.is_file(), "docs/reference.md is missing"
    return PAGE.read_text(encoding="utf-8")


def _spec(name: str | None = None) -> str:
    paths = [SPEC / name] if name else sorted(SPEC.glob("*.md"))
    return "\n".join(path.read_text(encoding="utf-8") for path in paths)


def _code(text: str) -> list[str]:
    """The text of every code span outside fenced blocks, and every line inside them."""
    prose = {number for number, _ in prose_lines(text)}
    found: list[str] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if number in prose:
            found += CODE_SPAN.findall(line)
        elif not FENCE.match(line):
            found.append(line)
    return found


def _names(heading: str) -> list[str]:
    """The code span that starts each row of the reference's first table under `## heading`."""
    rows = list(table_rows(_page(), heading))
    assert rows, f"docs/reference.md has no table under '## {heading}'"
    found = []
    for row in rows:
        match = NAME_CELL.fullmatch(row[0])
        assert match, f"a row of '## {heading}' doesn't start with one name in backticks: {row[0]!r}"
        found.append(match["name"])
    return found


def _row(heading: str, name: str) -> str:
    """The whole row of the reference's `## heading` table whose first cell is `name`."""
    (row,) = [cells for cells in table_rows(_page(), heading) if cells[0] == f"`{name}`"]
    return " | ".join(row)


def _lf_names(texts: list[str]) -> set[str]:
    return {f"lf:{match['name']}" for text in texts for match in LF_NAME.finditer(text)}


@pytest.mark.spec(DOCUMENTED)
def test_every_setting_is_in_the_reference() -> None:
    spec = [row[0].strip("`") for row in table_rows(_spec("settings.md"), "Settings")]

    assert len(spec) >= AT_LEAST["settings"]
    assert sorted(_names("Settings")) == sorted(spec)


@pytest.mark.spec(DOCUMENTED)
def test_every_check_is_in_the_reference() -> None:
    spec = set(CHECK_ID.findall(_spec()))

    assert len(spec) >= AT_LEAST["checks"]
    assert sorted(_names("System checks")) == sorted(spec)


@pytest.mark.spec(DOCUMENTED)
def test_every_stream_event_is_in_the_reference() -> None:
    spec = {match["name"] for code in _code(_spec()) for match in SSE_EVENT.finditer(code)}

    assert len(spec) >= AT_LEAST["stream events"]
    assert sorted(_names("Stream events")) == sorted(spec)


@pytest.mark.spec(DOCUMENTED)
def test_every_lf_name_is_in_the_reference() -> None:
    """The bus keys are the `lf:` names of wire-format.md's frames table; the rest are events."""
    spec = _lf_names([_spec()])
    keys = _lf_names([" ".join(row) for row in table_rows(_spec("wire-format.md"), "Frames")])

    assert len(spec) >= AT_LEAST["lf names"]
    assert "lf:<h>" in keys
    assert sorted(_lf_names(_names("Bus keys"))) == sorted(keys)
    assert sorted(_names("DOM events")) == sorted(spec - keys)


def _route(url: str) -> str:
    """The package route a URL of the spec resolves to, written as the spec writes it."""
    try:
        match = resolve(url.removeprefix(MOUNT), urlconf="django_live_fragments.urls")
    except Resolver404:
        pytest.fail(f"the spec names {url}, which no route of django_live_fragments.urls serves")
    return MOUNT + "/" + ROUTE_PARAMETER.sub(r"<\g<name>>", match.route)


@pytest.mark.spec(DOCUMENTED)
def test_every_url_is_in_the_reference() -> None:
    urls = set(URL.findall(_spec())) - {f"{MOUNT}/"}
    spec = {_route(url) for url in urls}

    assert len(spec) >= AT_LEAST["routes"]
    assert sorted(_names("URLs")) == sorted(spec)


@pytest.mark.spec(DOCUMENTED)
def test_every_stream_parameter_is_in_the_reference() -> None:
    stream = re.findall(rf"{MOUNT}/stream/\S*", _spec())
    spec = {match["name"] for url in stream for match in QUERY_PARAMETER.finditer(url)}
    row = _row("URLs", f"{MOUNT}/stream/")

    assert spec >= {"f", "since"}
    # Each parameter is described where it is named: `name` (what it is).
    assert sorted(name for name in spec if f"`{name}` (" not in row) == []
    assert "`Last-Event-ID`" in row


@pytest.mark.spec(DOCUMENTED)
def test_every_link_in_the_reference_resolves() -> None:
    broken = []
    for _, line in prose_lines(_page()):
        for match in LINK_TARGET.finditer(line):
            target = match["target"]
            if target.startswith(("http://", "https://")):
                continue
            file, _, fragment = target.partition("#")
            path = (PAGE.parent / file).resolve() if file else PAGE
            if not path.is_file() or (fragment and fragment not in anchors(path.read_text(encoding="utf-8"))):
                broken.append(target)

    assert broken == []
