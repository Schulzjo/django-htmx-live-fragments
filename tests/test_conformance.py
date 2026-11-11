"""A `spec` marker names a section that exists, and the spec's own links resolve."""

import re

import pytest

from tests.conformance import SPEC
from tests.conformance import anchor
from tests.conformance import anchors
from tests.conformance import prose_lines
from tests.conformance import sections

pytestmark = pytest.mark.spec("index.md#conformance")

LINK = re.compile(r"\]\((?P<target>[^)\s]+)\)")
# The inner run loads the plugin under test and none of the outer session's: pytest-django
# would set the test environment up a second time, inside the session that already has.
PLUGIN = ("-p", "tests.conformance", "-p", "no:django", "-p", "no:asyncio", "-p", "no:cacheprovider")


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
    assert not any(section.endswith("#chat/topics.py") or "chattopicspy" in section for section in sections())


def test_every_link_between_spec_sections_resolves() -> None:
    broken = []
    for path in sorted(SPEC.glob("*.md")):
        for number, line in enumerate(prose_lines(path.read_text(encoding="utf-8")), start=1):
            for link in LINK.finditer(line):
                file, hash_, name = link["target"].partition("#")
                if "://" in file or "/" in file or not hash_:
                    continue
                target = f"{file or path.name}#{name}"
                if target not in sections():
                    broken.append(f"{path.name}: {link['target']} (prose line {number})")

    assert broken == []
