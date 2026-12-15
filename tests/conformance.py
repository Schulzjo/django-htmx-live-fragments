"""The `spec` and `required` markers, their checks, and the report of what has a test.

A test that proves a spec rule is marked with the section it proves, written as the link
to it from `docs/spec/`: `@pytest.mark.spec("stream.md#limits-on-the-connect-path")`. A
test that is one of the required tests in acceptance.md is also marked with that row's
name: `@pytest.mark.required("idle subscription")`, and with the section the row links.
Loaded as a pytest plugin by `tests/conftest.py`. See docs/spec/index.md#conformance.

    uv run pytest --spec-report                 every section and required test, and what
                                                proves it; runs no test
    uv run pytest --spec-report-json=PATH       the same as JSON
    uv run pytest --spec-strict                 stop the run while a section or a required
                                                test has no test (CI's lint job)

The report and the strict check count every collected test, whatever `-m` selects, in four
tiers: server, bus, browser and capacity. The browser tests are collected only where
Playwright is installed.

The parser reads the Markdown the spec uses, not all of Markdown: a heading is `#`s at the
start of a line, without `_emphasis_` or HTML, a fence is not inside a blockquote, and a
table cell holds no `|`.
"""

import json
import re
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field
from functools import cache
from pathlib import Path

import pytest

SPEC = Path(__file__).resolve().parent.parent / "docs" / "spec"
ACCEPTANCE = "acceptance.md"
REQUIRED_TESTS = "Required tests"
HEADER_ROWS = 2  # a table's header and its delimiter row

# Sections with nothing a test can prove, each with the reason. --spec-strict skips them,
# and the report lists them. A section is exempt only if it promises nothing a user could
# observe the package doing; where required tests cover its consequences, the reason names them.
EXEMPT: Mapping[str, str] = {
    "acceptance.md#acceptance-criteria": (
        "the definition of production-ready for a release; its evidence is docs/readiness.md, not package behaviour"
    ),
    "acceptance.md#conformance": (
        "a property of the test suite, proved by CI's --spec-strict step; the check itself is tested under "
        "index.md#conformance"
    ),
    "acceptance.md#security": (
        "a release criterion; its consequences are proved by the attack table's tests under "
        "security.md#attacks-and-expected-results, among them the required tests `keyed IDOR`, `key type` and "
        "`over limit`, and the threat model's review is recorded in docs/threat-model.md"
    ),
    "acceptance.md#field-trial": (
        "evidence from production deployments after the release, not behaviour a test can show"
    ),
    "acceptance.md#required-tests": (
        "the table of required tests; each row's consequences are proved by its own required test, which "
        "--spec-strict checks"
    ),
    "backends.md#backends": "the file's title, with no rule of its own",
    "client.md#rules": "says how rules are named and cited; each rule lives in a subsection",
    "fragments.md#fragments-rendering-and-the-refresh-view": "the file's title, with no rule of its own",
    "index.md#specification": "the spec's introduction and table of files",
    "index.md#rules-the-package-cannot-check": (
        "obligations of the app; their consequences are proved by the required tests `keyed IDOR`, `key type` and "
        "`unpublished write`"
    ),
    "publishing.md#publishing": "the file's title, with no rule of its own",
    "recipes.md#recipes": (
        "the file's title; the recipes' consequences are proved by the required tests `live lists`, `widgets` and "
        "`inheritance, wrapper to content`"
    ),
    "recipes.md#append-only-feeds": "advice, no behaviour of its own; pattern A is proved by `live lists`",
    "security.md#security": "the file's title, with no rule of its own",
    "settings.md#settings-checks-and-exceptions": "the file's title, with no rule of its own",
    "wire-format.md#wire-format": "the file's title, with no rule of its own",
}

TIERS = ("server", "bus", "browser", "capacity")

HEADING = re.compile(r"#{1,6} +(?P<title>.+?)(?: +#+)?")
# A backtick fence's info string holds no backtick: "```code``` in prose" opens nothing.
FENCE = re.compile(r" {0,3}(?P<fence>`{3,}(?=[^`]*$)|~{3,})")
INLINE_LINK = re.compile(r"\[(?P<text>[^\]]*)\]\([^)]*\)")
NOT_IN_AN_ANCHOR = re.compile(r"[^\w\- ]")
LINK_TARGET = re.compile(r"\]\((?P<target>[^)\s]+)\)")
ROW_NAME = re.compile(r"\*\*(?P<name>.+?):?\*\*")

REPORT = pytest.StashKey["Coverage"]()


def prose_lines(text: str) -> Iterator[tuple[int, str]]:
    """The lines of a Markdown file outside its fenced code blocks, with their numbers.

    A `# comment` in a Python block is not a heading, and a link in a block is not a link.
    """
    fence: str | None = None
    for number, line in enumerate(text.splitlines(), start=1):
        match = FENCE.match(line)
        if fence is None:
            if match:
                fence = match["fence"]
            else:
                yield number, line
        elif match and match["fence"].startswith(fence) and not line.strip().strip(fence[0]):
            fence = None


def anchor(title: str) -> str:
    """A heading's anchor, by GitHub's rules: link text only, lower case, punctuation
    dropped, each space a hyphen."""
    text = INLINE_LINK.sub(lambda link: link["text"], title)
    return NOT_IN_AN_ANCHOR.sub("", text.lower()).replace(" ", "-")


def ordered_anchors(text: str) -> list[str]:
    """Every heading anchor in a Markdown file, in order. A repeated heading gets `-1`, `-2`, …"""
    found: list[str] = []
    seen: dict[str, int] = {}
    for _, line in prose_lines(text):
        heading = HEADING.fullmatch(line)
        if heading is None:
            continue
        base = anchor(heading["title"])
        count = seen.get(base, 0)
        seen[base] = count + 1
        found.append(base if count == 0 else f"{base}-{count}")
    return found


def anchors(text: str) -> set[str]:
    """Every heading anchor in a Markdown file."""
    return set(ordered_anchors(text))


@cache
def ordered_sections() -> tuple[str, ...]:
    """Every section of the spec, as `file.md#anchor`: files by name, sections in order."""
    return tuple(
        f"{path.name}#{name}"
        for path in sorted(SPEC.glob("*.md"))
        for name in ordered_anchors(path.read_text(encoding="utf-8"))
    )


@cache
def sections() -> frozenset[str]:
    """Every section of the spec, as `file.md#anchor`."""
    return frozenset(ordered_sections())


@dataclass(frozen=True)
class RequiredTest:
    """A row of acceptance.md's required tests: its name, and the sections its Spec cell
    links. A row whose link leaves `docs/spec/` (a repository convention) has none."""

    name: str
    sections: tuple[str, ...]


def table_rows(text: str, heading: str) -> Iterator[list[str]]:
    """The cells of each body row of the first table under `## heading`."""
    inside = False
    table_lines = 0
    for _, line in prose_lines(text):
        if line.startswith("## "):
            if inside:
                return
            inside = line[3:].strip() == heading
        elif inside and line.startswith("|"):
            table_lines += 1
            if table_lines > HEADER_ROWS:
                yield [cell.strip() for cell in line.strip().strip("|").split("|")]
        elif inside and table_lines:
            return


def required_tests_in(text: str, file: str = ACCEPTANCE) -> dict[str, RequiredTest]:
    """The required tests of an acceptance file, by name: the bold text that starts a row,
    without its colon. The last cell links the sections the test proves."""
    found: dict[str, RequiredTest] = {}
    for cells in table_rows(text, REQUIRED_TESTS):
        name = ROW_NAME.match(cells[0])
        if name is None:
            message = f"a required test without a **name**: {cells[0][:60]!r}"
            raise ValueError(message)
        linked = []
        for link in LINK_TARGET.finditer(cells[-1]):
            target_file, _, target = link["target"].partition("#")
            if "/" not in target_file and ":" not in target_file:
                linked.append(f"{target_file or file}#{target}")
        if name["name"] in found:
            message = f"two required tests named {name['name']!r}"
            raise ValueError(message)
        found[name["name"]] = RequiredTest(name["name"], tuple(linked))
    return found


@cache
def required_tests() -> Mapping[str, RequiredTest]:
    """acceptance.md's required tests, by name."""
    return required_tests_in((SPEC / ACCEPTANCE).read_text(encoding="utf-8"))


def _spec_problem(mark: pytest.Mark) -> str | None:
    if mark.kwargs or len(mark.args) != 1 or not isinstance(mark.args[0], str):
        return 'takes exactly one string, such as spec("stream.md#stream-lifecycle")'
    section = mark.args[0]
    if "#" not in section:
        return f"{section!r} names a file; name the section, as file.md#anchor"
    if section not in sections():
        return f"{section!r} is not a section of docs/spec/"
    return None


def _required_problem(mark: pytest.Mark, item: pytest.Item) -> str | None:
    if mark.kwargs or len(mark.args) != 1 or not isinstance(mark.args[0], str):
        return 'takes exactly one string, such as required("idle subscription")'
    row = required_tests().get(mark.args[0])
    if row is None:
        return f"{mark.args[0]!r} is not a required test in acceptance.md"
    marked = {spec.args[0] for spec in item.iter_markers("spec") if spec.args}
    if row.sections and marked.isdisjoint(row.sections):
        return f"{row.name!r} proves {', '.join(row.sections)}; mark the test with spec(…) for it"
    return None


def _problems(item: pytest.Item) -> Iterator[str]:
    for mark in item.iter_markers("spec"):
        if (problem := _spec_problem(mark)) is not None:
            yield problem
    for mark in item.iter_markers("required"):
        if (problem := _required_problem(mark, item)) is not None:
            yield problem


def _tier(item: pytest.Item) -> str:
    if item.get_closest_marker("browser"):
        return "browser"
    if item.get_closest_marker("bus"):
        return "bus"
    if item.get_closest_marker("capacity"):
        return "capacity"
    return "server"


def _add(tests: list[str], test: str) -> None:
    if test not in tests:
        tests.append(test)


@dataclass
class Coverage:
    """Which collected tests prove each section, by tier, and which are each required test.
    A parametrized test counts once."""

    sections: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    required: dict[str, list[str]] = field(default_factory=dict)

    @classmethod
    def of(cls, items: list[pytest.Item]) -> "Coverage":
        coverage = cls(
            sections={section: {tier: [] for tier in TIERS} for section in ordered_sections()},
            required={name: [] for name in required_tests()},
        )
        for item in items:
            test = item.nodeid.partition("[")[0]
            for mark in item.iter_markers("spec"):
                _add(coverage.sections[mark.args[0]][_tier(item)], test)
            for mark in item.iter_markers("required"):
                _add(coverage.required[mark.args[0]], test)
        return coverage

    def untested_sections(self) -> list[str]:
        return [
            section for section, tiers in self.sections.items() if section not in EXEMPT and not any(tiers.values())
        ]

    def missing_required(self) -> list[str]:
        return [name for name, tests in self.required.items() if not tests]

    def as_json(self) -> dict[str, object]:
        rows = required_tests()
        return {
            "sections": {
                section: {
                    **tiers,
                    "required": [name for name, row in rows.items() if section in row.sections],
                    "exempt": EXEMPT.get(section),
                }
                for section, tiers in self.sections.items()
            },
            "required": {
                name: {"sections": list(rows[name].sections), "tests": tests} for name, tests in self.required.items()
            },
        }

    def lines(self) -> Iterator[str]:
        rows = required_tests()
        tested = len(self.sections) - len(self.untested_sections()) - len(EXEMPT)
        written = len(self.required) - len(self.missing_required())
        yield (
            f"{len(self.sections)} sections: {tested} with a marked test, {len(EXEMPT)} exempt; "
            f"{len(self.required)} required tests: {written} written"
        )
        current_file = None
        for section, tiers in self.sections.items():
            file, _, name = section.partition("#")
            if file != current_file:
                current_file = file
                yield ""
                yield file
            counts = ", ".join(f"{len(tiers[tier])} {tier}" for tier in TIERS)
            exempt = f"  exempt: {EXEMPT[section]}" if section in EXEMPT else ""
            yield f"  #{name}: {counts}{exempt}"
            yield from self._required_lines(row for row in rows.values() if section in row.sections)
        outside = [row for row in rows.values() if not row.sections]
        if outside:
            yield ""
            yield "required tests that prove no spec section"
            yield from self._required_lines(outside)

    def _required_lines(self, rows: Iterable[RequiredTest]) -> Iterator[str]:
        for row in rows:
            yield f"      required: {row.name}: {'written' if self.required[row.name] else 'missing'}"


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("spec", "spec conformance (tests/conformance.py)")
    group.addoption(
        "--spec-report",
        action="store_true",
        help="list every spec section and required test with the tests that prove it; run no test",
    )
    group.addoption("--spec-report-json", metavar="PATH", help="write that report as JSON to PATH; run no test")
    group.addoption(
        "--spec-strict",
        action="store_true",
        help="stop the run while a spec section or a required test of acceptance.md has no test",
    )


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "spec(section): the spec section this test proves, as file.md#anchor relative to docs/spec/",
    )
    config.addinivalue_line(
        "markers",
        "required(name): the required test of docs/spec/acceptance.md this test is, by the name in its row",
    )


# First, so the report and the strict check see the tests `-m` is about to deselect.
@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    problems = [f"  {item.nodeid}: {problem}" for item in items for problem in _problems(item)]
    if problems:
        raise pytest.UsageError("\n".join(["spec markers that don't name a section or a required test:", *problems]))

    report = config.getoption("spec_report") or config.getoption("spec_report_json")
    if not (report or config.getoption("spec_strict")):
        return
    coverage = Coverage.of(items)
    if config.getoption("spec_strict"):
        gaps = [f"  {section}: no marked test" for section in coverage.untested_sections()]
        gaps += [f"  required test {name!r}: not written" for name in coverage.missing_required()]
        if gaps:
            raise pytest.UsageError("\n".join(["spec conformance (--spec-strict):", *gaps]))
    if report:
        config.stash[REPORT] = coverage
        config.hook.pytest_deselected(items=list(items))
        items.clear()


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter, config: pytest.Config) -> None:
    coverage = config.stash.get(REPORT, None)
    if coverage is None:
        return
    if path := config.getoption("spec_report_json"):
        Path(path).write_text(json.dumps(coverage.as_json(), indent=2) + "\n", encoding="utf-8")
    if config.getoption("spec_report"):
        terminalreporter.write_sep("=", "spec report")
        for line in coverage.lines():
            terminalreporter.write_line(line)


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session) -> None:
    # A report deselects every test on purpose; that is not "no tests collected".
    if REPORT in session.config.stash and session.exitstatus == pytest.ExitCode.NO_TESTS_COLLECTED:
        session.exitstatus = pytest.ExitCode.OK
