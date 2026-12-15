"""`docs/readiness.md`: a row per criterion of acceptance.md, each with its target, its result
and a link to the evidence (docs/spec/acceptance.md#acceptance-criteria).

A tripwire for a criterion added to acceptance.md without a row, a row without evidence, a
summary that no longer names what is not met, and a link that no longer resolves. Whether
a measured number matches the run it links is read by a reviewer, not here.
"""

import re
from pathlib import Path

from tests.conformance import EXEMPT
from tests.conformance import HEADING
from tests.conformance import LINK_TARGET
from tests.conformance import SPEC
from tests.conformance import anchor
from tests.conformance import anchors
from tests.conformance import prose_lines
from tests.conformance import required_tests
from tests.conformance import sections
from tests.conformance import table_rows

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "docs" / "readiness.md"
ACCEPTANCE = SPEC / "acceptance.md"
SUMMARY = "Summary"
COLUMNS = ("Criterion", "Target", "Result", "Evidence")
# A section whose table repeats acceptance.md's, row for row, by its first cell.
ROW_FOR_ROW = ("Fault injection", "Capacity and endurance")
# Every other section's criteria, one row each. A section that is a list of criteria has
# a row per bullet with no bullets under it, but the field trial's 1.0 bullet, which isn't
# a gate of production-ready.
CRITERIA = {
    "Conformance": ("Every spec rule has a marked test, and the CI check passes",),
    "The freshness invariant": (
        "Every fragment of a visible page shows the current state within T of recovery, under the oracle",
    ),
    "Randomised state testing": ("The Hypothesis state machine's two properties hold",),
    "Security": ("Every row of the attack table is a test, and the threat model has been reviewed",),
    "Compatibility": (
        "The server tests",
        "The browser tests",
        "The bus tests",
        "Deployment docs verified by deploying from them",
    ),
    "Packaging and documentation": (
        "The wheel installed from TestPyPI",
        "The licences of `valkey` and `redis`",
        "The fresh-reader test",
        "Every setting, check, event name and URL in the spec is in the reference docs",
    ),
    "Field trial": ("Production-ready",),
    "Required tests": ("Every required test of acceptance.md is written, marked, and passes",),
}
BULLETED = ("Compatibility", "Packaging and documentation", "Field trial")
NOT_A_GATE = {"Field trial": 1}
BULLET = re.compile(r"(?P<indent> *)- ")
RUN = r"\(https://github\.com/[\w.-]+/[\w.-]+/actions/runs/\d+\)"
# Evidence a reader can open: a run, or the list of a workflow's runs.
RUNS = re.compile(r"\]\(https://github\.com/[\w.-]+/[\w.-]+/actions/(?:runs/\d+|workflows/[\w.-]+\.yml)\)")
COUNTS = re.compile(
    r"(?P<sections>\d+) sections, (?P<tested>\d+) with a marked test and (?P<exempt>\d+) exempt by name with "
    r"their reasons; (?P<written>\d+) of (?P<required>\d+) required tests written"
)
MET, NOT_MET, RECORDED, NO_EVIDENCE = "**Met**", "**Not met**", "**Recorded**", "**No evidence**"
RESULTS = (MET, NOT_MET, RECORDED, NO_EVIDENCE)
CITED_TEST = re.compile(r"\[`(?P<file>tests/[\w/]+\.py)::(?P<name>test_\w+)`\]")
SUMMARY_ITEM = re.compile(r"- \[(?P<section>[^\]]+)\]\(#(?P<anchor>[\w-]+)\): (?P<criterion>.+)")


def _text() -> str:
    assert PAGE.is_file(), "docs/readiness.md is missing"
    return PAGE.read_text(encoding="utf-8")


def _sections(text: str) -> list[str]:
    return [
        match["title"] for _, line in prose_lines(text) if (match := HEADING.fullmatch(line)) and line.startswith("## ")
    ]


def _rows() -> dict[str, list[list[str]]]:
    text = _text()
    return {section: list(table_rows(text, section)) for section in _sections(text) if section != SUMMARY}


def test_every_section_of_acceptance_md_has_a_table() -> None:
    rows = _rows()

    assert list(rows) == _sections(ACCEPTANCE.read_text(encoding="utf-8"))
    assert [section for section, table in rows.items() if not table] == []


def test_the_fault_and_capacity_tables_name_every_row_of_acceptance_md() -> None:
    rows = _rows()
    acceptance = ACCEPTANCE.read_text(encoding="utf-8")

    for section in ROW_FOR_ROW:
        assert [row[0] for row in rows[section]] == [row[0] for row in table_rows(acceptance, section)], section


def _leaf_bullets(section: str) -> int:
    """The bullets of an acceptance.md section with no bullet under them."""
    lines, inside = [], False
    for _, line in prose_lines(ACCEPTANCE.read_text(encoding="utf-8")):
        if line.startswith("## "):
            inside = line[3:].strip() == section
        elif inside and (match := BULLET.match(line)):
            lines.append(len(match["indent"]))
    return sum(1 for i, depth in enumerate(lines) if i + 1 == len(lines) or lines[i + 1] <= depth)


def test_every_other_section_names_each_of_its_criteria() -> None:
    rows = _rows()

    assert set(CRITERIA) | set(ROW_FOR_ROW) == set(rows)
    for section, criteria in CRITERIA.items():
        assert tuple(row[0] for row in rows[section]) == criteria, section
    for section in BULLETED:
        assert _leaf_bullets(section) == len(CRITERIA[section]) + NOT_A_GATE.get(section, 0), section


def test_the_conformance_counts_are_the_suites() -> None:
    counts = COUNTS.search(_rows()["Conformance"][0][2])

    assert counts, "the conformance row doesn't give its counts"
    assert int(counts["sections"]) == len(sections())
    assert int(counts["exempt"]) == len(EXEMPT)
    # --spec-strict in CI holds every section not exempt to a marked test.
    assert int(counts["tested"]) == len(sections()) - len(EXEMPT)
    assert int(counts["written"]) == int(counts["required"]) == len(required_tests())


def test_every_row_has_a_target_a_result_and_evidence() -> None:
    for section, table in _rows().items():
        for row in table:
            assert len(row) == len(COLUMNS), (section, row)
            criterion, target, result, evidence = row
            assert criterion, (section, row)
            assert target, (section, row)
            assert result.startswith(RESULTS), (section, row)
            assert result.removeprefix(next(word for word in RESULTS if result.startswith(word))).strip(), (
                f"a result says no more than its verdict: {section}, {criterion}"
            )
            if not result.startswith(NO_EVIDENCE):
                assert RUNS.search(evidence), f"no link to a run: {section}, {criterion}"


def test_the_summary_names_exactly_the_rows_not_met() -> None:
    lines = [line for _, line in prose_lines(_text())]
    start = lines.index(f"## {SUMMARY}")
    end = next(i for i in range(start + 1, len(lines)) if lines[i].startswith("## "))
    items = [match for line in lines[start:end] if (match := SUMMARY_ITEM.fullmatch(line))]
    listed = [(match["section"], match["criterion"]) for match in items]
    not_met = [
        (section, row[0])
        for section, table in _rows().items()
        for row in table
        if row[2].startswith((NOT_MET, NO_EVIDENCE))
    ]

    assert listed == not_met
    assert [match["anchor"] for match in items] == [anchor(section) for section, _ in listed]
    assert ("**Production-ready: no.**" in "\n".join(lines[start:end])) == bool(not_met)


def test_the_required_tests_only_the_capacity_run_runs_link_it() -> None:
    """CI's run runs no capacity test, so a required test proved there links the capacity run."""
    names = {
        match[1]
        for path in (ROOT / "tests" / "capacity").glob("test_*.py")
        for match in re.finditer(r'mark\.required\("([^"]+)"\)', path.read_text(encoding="utf-8"))
    }
    evidence = _rows()["Required tests"][0][3]

    assert names, "no required test is in the capacity tier"
    assert [name for name in sorted(names) if not re.search(rf"`{name}` in the \[capacity run\]{RUN}", evidence)] == []


def test_every_link_resolves() -> None:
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


def test_every_test_the_page_cites_exists() -> None:
    cited = CITED_TEST.findall(_text())

    assert cited, "the page cites no test"
    missing = [
        f"{file}::{name}"
        for file, name in cited
        if not re.search(rf"^(?:async )?def {name}\(", (ROOT / file).read_text(encoding="utf-8"), re.MULTILINE)
    ]
    assert missing == []
