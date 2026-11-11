"""The decision log stays well-formed, and every accepted decision is anchored in the spec.

A decision file is `<date>-<slug>.md`. From 0.1.0 it is never renamed, and the only edit it
receives after acceptance is its status line when it is superseded; until then the seed
decisions are edited in place (AGENTS.md, "How a change is made"). Links run from the
living spec to the immutable decisions, never back: each spec section a decision shaped
ends with a `**Why:**` line, so restructuring the spec never edits a decision.
"""

import datetime as dt
import re
from pathlib import Path

import pytest

DOCS = Path(__file__).resolve().parent.parent / "docs"
DECISIONS = DOCS / "decisions"
SPEC = DOCS / "spec"
FILENAME = re.compile(r"(?P<date>\d{4}-\d{2}-\d{2})-[a-z0-9]+(?:-[a-z0-9]+)*\.md")
REFERENCE = re.compile(r"\d{4}-\d{2}-\d{2}-[a-z0-9]+(?:-[a-z0-9]+)*")
FIELDS = ("Status", "Supersedes", "Superseded by", "Revisit")
STATUSES = {"accepted", "superseded"}
NONE = "—"
WHY_LINE = re.compile(r"^\*\*Why:\*\* (?P<links>.+)$", re.MULTILINE)
DECISION_LINK = re.compile(r"\]\(\.\./decisions/(?P<stem>[^)#]+)\.md\)")
MARKDOWN_LINK = re.compile(r"\]\((?P<target>[^)\s]+)\)")

FILES = sorted(DECISIONS.glob("*.md"))


def _status_line(path: Path) -> dict[str, str]:
    line = next(
        (line for line in path.read_text(encoding="utf-8").splitlines() if line.startswith("Status:")),
        None,
    )
    assert line is not None, f"{path.name} has no status line"
    fields = dict(part.split(": ", 1) for part in line.split(" · "))
    assert tuple(fields) == FIELDS, f"{path.name}: the status line must have exactly {', '.join(FIELDS)}, in order"
    return fields


def _references(value: str) -> set[str]:
    return set() if value == NONE else set(REFERENCE.findall(value))


def test_the_decision_log_is_not_empty() -> None:
    assert FILES


@pytest.mark.parametrize("path", FILES, ids=lambda path: path.name)
def test_the_filename_is_a_real_date_and_a_slug(path: Path) -> None:
    match = FILENAME.fullmatch(path.name)

    assert match, f"{path.name} is not <YYYY-MM-DD>-<slug>.md"
    dt.date.fromisoformat(match["date"])


@pytest.mark.parametrize("path", FILES, ids=lambda path: path.name)
def test_the_status_is_valid_and_matches_superseded_by(path: Path) -> None:
    fields = _status_line(path)

    assert fields["Status"] in STATUSES
    assert (fields["Status"] == "superseded") == (fields["Superseded by"] != NONE)


@pytest.mark.parametrize("path", FILES, ids=lambda path: path.name)
def test_supersession_links_name_files_that_exist(path: Path) -> None:
    fields = _status_line(path)
    referenced = _references(fields["Supersedes"]) | _references(fields["Superseded by"])

    missing = sorted(name for name in referenced if not (DECISIONS / f"{name}.md").is_file())

    assert missing == []


def test_both_sides_of_every_supersession_agree() -> None:
    supersedes = {path.stem: _references(_status_line(path)["Supersedes"]) for path in FILES}
    superseded_by = {path.stem: _references(_status_line(path)["Superseded by"]) for path in FILES}

    one_sided = sorted(
        [
            f"{new} supersedes {old}, but {old} doesn't name it"
            for new, olds in supersedes.items()
            for old in olds
            if new not in superseded_by.get(old, set())
        ]
        + [
            f"{old} is superseded by {new}, but {new} doesn't name it"
            for old, news in superseded_by.items()
            for new in news
            if old not in supersedes.get(new, set())
        ]
    )

    assert one_sided == []


@pytest.mark.parametrize("path", FILES, ids=lambda path: path.name)
def test_a_decision_links_only_to_other_decisions(path: Path) -> None:
    targets = MARKDOWN_LINK.findall(path.read_text(encoding="utf-8"))

    outside = [target for target in targets if "://" not in target and not FILENAME.fullmatch(target.partition("#")[0])]

    assert outside == [], "a decision is never edited, so a link into the spec or a proposal rots"


def _why_links() -> dict[str, set[str]]:
    """Decision stem → the spec files whose **Why:** lines link it."""
    linked: dict[str, set[str]] = {}
    for path in sorted(SPEC.glob("*.md")):
        for line in WHY_LINE.finditer(path.read_text(encoding="utf-8")):
            for link in DECISION_LINK.finditer(line["links"]):
                linked.setdefault(link["stem"], set()).add(path.name)
    return linked


def test_every_accepted_decision_is_anchored_in_the_spec() -> None:
    accepted = {path.stem for path in FILES if _status_line(path)["Status"] == "accepted"}

    unanchored = sorted(accepted - set(_why_links()))

    assert unanchored == [], "add a **Why:** line to the spec section each of these shaped"


def test_why_lines_link_accepted_decisions_that_exist() -> None:
    status = {path.stem: _status_line(path)["Status"] for path in FILES}

    wrong = sorted(
        f"{spec_file} links {stem} ({status.get(stem, 'missing')})"
        for stem, spec_files in _why_links().items()
        for spec_file in spec_files
        if status.get(stem) != "accepted"
    )

    assert wrong == []
