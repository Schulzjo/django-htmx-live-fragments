"""A `spec` marker names a section that exists, a `required` marker a required test of
acceptance.md, the spec's own links resolve, and the report counts what proves each."""

import json
import re

import pytest

from tests import conformance
from tests.conformance import EXEMPT
from tests.conformance import SPEC
from tests.conformance import RequiredTest
from tests.conformance import anchor
from tests.conformance import anchors
from tests.conformance import ordered_anchors
from tests.conformance import prose_lines
from tests.conformance import required_tests
from tests.conformance import required_tests_in
from tests.conformance import sections

pytestmark = pytest.mark.spec("index.md#conformance")

LINK = re.compile(r"\]\((?P<target>[^)\s]+)\)")
PLUGIN = ("-p", "tests.conformance", "-p", "no:cacheprovider")


@pytest.fixture(autouse=True)
def _only_the_plugin_under_test(monkeypatch: pytest.MonkeyPatch) -> None:
    # The inner run loads no installed plugin: pytest-django would set the test environment
    # up a second time, inside the session that already has.
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")


def _run(pytester: pytest.Pytester, marker: str) -> pytest.RunResult:
    pytester.makepyfile(
        f"""
        import pytest

        @pytest.mark.spec({marker})
        def test_marked():
            pass
        """,
    )
    return pytester.runpytest(*PLUGIN, "--strict-markers")


def test_a_marker_naming_a_section_is_accepted(pytester: pytest.Pytester) -> None:
    result = _run(pytester, '"index.md#conformance"')

    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(
    ("marker", "message"),
    [
        ('"index.md#no-such-section"', "*test_marked: 'index.md#no-such-section' is not a section of docs/spec/"),
        ('"no-such-file.md#conformance"', "*test_marked: 'no-such-file.md#conformance' is not a section*"),
        ('"index.md"', "*test_marked: 'index.md' names a file; name the section*"),
        ("", "*test_marked: takes exactly one string*"),
        ('"index.md#conformance", "stream.md#stream-lifecycle"', "*test_marked: takes exactly one string*"),
        ('section="index.md#conformance"', "*test_marked: takes exactly one string*"),
    ],
)
def test_a_marker_naming_anything_else_stops_the_run(pytester: pytest.Pytester, marker: str, message: str) -> None:
    result = _run(pytester, marker)

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines([message])


def test_a_marker_on_a_class_or_a_module_is_checked(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        """
        import pytest

        pytestmark = pytest.mark.spec("index.md#from-the-module")

        @pytest.mark.spec("index.md#from-the-class")
        class TestMarked:
            def test_marked(self):
                pass
        """,
    )

    result = pytester.runpytest(*PLUGIN)

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*'index.md#from-the-class'*", "*'index.md#from-the-module'*"])


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("The loop", "the-loop"),
        ("`PubSubBackend` and its client libraries", "pubsubbackend-and-its-client-libraries"),
        ("Concepts a user holds (the budget)", "concepts-a-user-holds-the-budget"),
        ("A [linked](other.md#x) heading", "a-linked-heading"),
        ("Before — after", "before--after"),
        ("snake_case stays", "snake_case-stays"),
    ],
)
def test_an_anchor_follows_githubs_rules(title: str, expected: str) -> None:
    assert anchor(title) == expected


def test_a_comment_in_a_code_block_is_not_a_heading() -> None:
    text = "# Title\n\n```python\n# chat/topics.py\n```\n\n~~~\n## also code\n~~~\n\n## Real\n"

    assert anchors(text) == {"title", "real"}


def test_a_repeated_heading_is_numbered() -> None:
    assert anchors("## Limits\n\n## Limits\n\n## Limits\n") == {"limits", "limits-1", "limits-2"}


def test_the_spec_has_sections() -> None:
    assert "index.md#conformance" in sections()
    assert not any("chattopicspy" in section for section in sections())


def test_inline_code_at_the_start_of_a_line_opens_no_code_block() -> None:
    text = "```inline``` is code\n\n## After\n"

    assert anchors(text) == {"after"}


def test_every_link_inside_the_spec_resolves() -> None:
    broken = []
    for path in sorted(SPEC.glob("*.md")):
        for number, line in prose_lines(path.read_text(encoding="utf-8")):
            for link in LINK.finditer(line):
                target = link["target"]
                if "://" in target or target.startswith(("../", "mailto:")):
                    continue
                file, hash_, name = target.partition("#")
                found = f"{file or path.name}#{name}" in sections() if hash_ else (SPEC / file).is_file()
                if not found:
                    broken.append(f"{path.name}:{number}: {target}")

    assert broken == []


def test_anchors_keep_the_order_of_their_headings() -> None:
    assert ordered_anchors("# Title\n\n## Later\n\n## Earlier\n") == ["title", "later", "earlier"]


REQUIRED = """\
## Required tests

Named tests.

| Test | Pins | Spec |
|---|---|---|
| **idle subscription:** a subscription idle for 30 s | a default timeout | [backends.md](backends.md#interface) |
| **burst** (browser): 20 publishes | queue | [client.md](client.md#refreshing), [bounds](#the-freshness-invariant) |
| **template comments:** none multi-line | text | none: a convention ([AGENTS.md](../../AGENTS.md#conventions)) |

After the table.

## Next

| Test | Pins | Spec |
|---|---|---|
| **not required** | x | [a.md](a.md#b) |
"""


def test_a_required_test_is_named_by_its_bold_text_and_proves_the_sections_it_links() -> None:
    assert required_tests_in(REQUIRED) == {
        "idle subscription": RequiredTest("idle subscription", ("backends.md#interface",)),
        "burst": RequiredTest("burst", ("client.md#refreshing", "acceptance.md#the-freshness-invariant")),
        "template comments": RequiredTest("template comments", ()),
    }


def test_two_required_tests_with_one_name_are_refused() -> None:
    twice = REQUIRED.replace("**idle subscription:**", "**burst:**")

    with pytest.raises(ValueError, match="two required tests named 'burst'"):
        required_tests_in(twice)


def test_every_required_test_in_acceptance_md_proves_sections_that_exist() -> None:
    rows = required_tests()

    assert rows["idle subscription"].sections == ("backends.md#pubsubbackend-and-its-client-libraries",)
    assert rows["template comments"].sections == ()
    assert [section for row in rows.values() for section in row.sections if section not in sections()] == []


def test_every_exempt_section_exists() -> None:
    assert set(EXEMPT) <= sections()


def test_every_exemption_states_its_reason() -> None:
    assert EXEMPT, "nothing is exempt: the spec's file titles have no rule a test can prove"
    assert [section for section, reason in EXEMPT.items() if len(reason.split()) < 3] == []  # noqa: PLR2004


def _lint_job() -> str:
    text = (SPEC.parent.parent / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    match = re.search(r"^  lint:\n(.*?)(?=^  \S|\Z)", text, re.MULTILINE | re.DOTALL)
    assert match, "ci.yml has no `lint` job"
    return match.group(1)


def test_ci_runs_the_strict_check_where_every_tier_is_collected() -> None:
    job = _lint_job()

    # Every default group, the browser group with Playwright among them: without it the
    # browser tests aren't collected, and a section only they prove reads as untested.
    assert re.search(r"^\s+- run: uv sync --locked$", job, re.MULTILINE)
    # No path and no -k: the check counts every test the run collects.
    assert re.search(r"^\s+- run: uv run --frozen pytest --spec-strict --spec-report$", job, re.MULTILINE)
    assert "if:" not in job
    assert "continue-on-error" not in job


def _run_required(pytester: pytest.Pytester, required: str, spec: str) -> pytest.RunResult:
    pytester.makepyfile(
        f"""
        import pytest

        @pytest.mark.spec({spec})
        @pytest.mark.required({required})
        def test_marked():
            pass
        """,
    )
    return pytester.runpytest(*PLUGIN, "--strict-markers")


def test_a_required_marker_with_its_rows_section_is_accepted(pytester: pytest.Pytester) -> None:
    result = _run_required(pytester, '"two users"', '"index.md#the-loop"')

    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(
    ("required", "spec", "message"),
    [
        (
            '"no such test"',
            '"index.md#the-loop"',
            "*test_marked: 'no such test' is not a required test in acceptance.md",
        ),
        (
            '"two users"',
            '"index.md#conformance"',
            "*test_marked: 'two users' proves index.md#the-loop; mark the test*",
        ),
        ("", '"index.md#the-loop"', "*test_marked: takes exactly one string, such as required*"),
    ],
)
def test_a_required_marker_naming_anything_else_stops_the_run(
    pytester: pytest.Pytester, required: str, spec: str, message: str
) -> None:
    result = _run_required(pytester, required, spec)

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines([message])


def _suite(pytester: pytest.Pytester) -> None:
    pytester.makeini(
        "[pytest]\nmarkers =\n    browser: a browser test\n    bus: a bus test\n    capacity: a capacity test\n"
    )
    pytester.makepyfile(
        """
        import pytest

        @pytest.mark.spec("index.md#the-loop")
        @pytest.mark.required("two users")
        @pytest.mark.browser
        def test_two_users():
            assert False, "a report runs no test"

        @pytest.mark.spec("index.md#the-loop")
        @pytest.mark.parametrize("n", [1, 2])
        def test_the_loop(n):
            assert False, "a report runs no test"

        @pytest.mark.spec("index.md#the-loop")
        @pytest.mark.capacity
        def test_the_loop_under_load():
            assert False, "a report runs no test"
        """,
    )


def test_the_report_counts_each_sections_tests_by_tier_and_runs_none(pytester: pytest.Pytester) -> None:
    _suite(pytester)

    result = pytester.runpytest(*PLUGIN, "--spec-report", "-m", "not browser")

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(deselected=4)
    result.stdout.fnmatch_lines(
        [
            "*spec report*",
            "* sections: 1 with a marked test, * required tests: 1 written",
            "index.md",
            "  #the-loop: 1 server, 0 bus, 1 browser, 1 capacity",
            "      required: two users: written",
        ],
    )
    result.stdout.fnmatch_lines(
        [
            "  #pubsubbackend-and-its-client-libraries: 0 server, 0 bus, 0 browser, 0 capacity",
            "      required: idle subscription: missing",
        ]
    )
    result.stdout.fnmatch_lines(
        ["required tests that prove no spec section", "      required: template comments: missing"]
    )


def test_the_json_report_lists_the_tests_of_each_section_and_required_test(pytester: pytest.Pytester) -> None:
    _suite(pytester)
    path = pytester.path / "report.json"

    result = pytester.runpytest(*PLUGIN, f"--spec-report-json={path}")

    assert result.ret == pytest.ExitCode.OK
    report = json.loads(path.read_text(encoding="utf-8"))
    loop = report["sections"]["index.md#the-loop"]
    assert [test.partition("::")[2] for test in loop["server"]] == ["test_the_loop"]
    assert [test.partition("::")[2] for test in loop["browser"]] == ["test_two_users"]
    assert [test.partition("::")[2] for test in loop["capacity"]] == ["test_the_loop_under_load"]
    assert loop["required"] == ["two users"]
    assert loop["exempt"] is None
    assert report["required"]["idle subscription"] == {
        "sections": ["backends.md#pubsubbackend-and-its-client-libraries"],
        "tests": [],
    }


def test_strict_stops_the_run_while_a_section_or_a_required_test_has_no_test(pytester: pytest.Pytester) -> None:
    _suite(pytester)

    result = pytester.runpytest(*PLUGIN, "--spec-strict")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*spec conformance (--spec-strict):", "  index.md#conformance: no marked test"])
    result.stderr.fnmatch_lines(["  required test 'idle subscription': not written"])
    result.stderr.no_fnmatch_line("*index.md#the-loop*")
    result.stderr.no_fnmatch_line("*'two users'*")


def test_strict_stops_the_run_with_the_report_as_ci_runs_it(pytester: pytest.Pytester) -> None:
    _suite(pytester)

    result = pytester.runpytest(*PLUGIN, "--spec-strict", "--spec-report")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*spec conformance (--spec-strict):", "  index.md#conformance: no marked test"])
    result.stderr.fnmatch_lines(["  required test 'idle subscription': not written"])


def test_strict_skips_an_exempt_section(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(conformance, "EXEMPT", {"index.md#conformance": "a test proves it by name"})
    _suite(pytester)

    result = pytester.runpytest(*PLUGIN, "--spec-strict")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.no_fnmatch_line("*index.md#conformance*")


def test_without_the_options_the_tests_run(pytester: pytest.Pytester) -> None:
    _suite(pytester)

    result = pytester.runpytest(*PLUGIN, "-m", "not browser and not capacity")

    result.assert_outcomes(failed=2, deselected=2)
