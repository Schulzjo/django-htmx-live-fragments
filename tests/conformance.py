"""The `spec` marker, and the check that it names a section of the spec that exists.

A test that proves a spec rule is marked with the section it proves, written as the link
to it from `docs/spec/`: `@pytest.mark.spec("stream.md#limits-on-the-connect-path")`.
Loaded as a pytest plugin by `tests/conftest.py`. See docs/spec/index.md#conformance.

The parser reads the Markdown the spec uses, not all of Markdown: a heading is `#`s at the
start of a line, without `_emphasis_` or HTML, and a fence is not inside a blockquote.
"""

import re
from collections.abc import Iterator
from functools import cache
from pathlib import Path

import pytest

SPEC = Path(__file__).resolve().parent.parent / "docs" / "spec"

HEADING = re.compile(r"#{1,6} +(?P<title>.+?)(?: +#+)?")
# A backtick fence's info string holds no backtick: "```code``` in prose" opens nothing.
FENCE = re.compile(r" {0,3}(?P<fence>`{3,}(?=[^`]*$)|~{3,})")
INLINE_LINK = re.compile(r"\[(?P<text>[^\]]*)\]\([^)]*\)")
NOT_IN_AN_ANCHOR = re.compile(r"[^\w\- ]")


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


def anchors(text: str) -> set[str]:
    """Every heading anchor in a Markdown file. A repeated heading gets `-1`, `-2`, …"""
    found: set[str] = set()
    seen: dict[str, int] = {}
    for _, line in prose_lines(text):
        heading = HEADING.fullmatch(line)
        if heading is None:
            continue
        base = anchor(heading["title"])
        count = seen.get(base, 0)
        seen[base] = count + 1
        found.add(base if count == 0 else f"{base}-{count}")
    return found


@cache
def sections() -> frozenset[str]:
    """Every section of the spec, as `file.md#anchor`."""
    return frozenset(
        f"{path.name}#{name}"
        for path in sorted(SPEC.glob("*.md"))
        for name in anchors(path.read_text(encoding="utf-8"))
    )


def _problem(mark: pytest.Mark) -> str | None:
    if mark.kwargs or len(mark.args) != 1 or not isinstance(mark.args[0], str):
        return 'takes exactly one string, such as spec("stream.md#stream-lifecycle")'
    section = mark.args[0]
    if "#" not in section:
        return f"{section!r} names a file; name the section, as file.md#anchor"
    if section not in sections():
        return f"{section!r} is not a section of docs/spec/"
    return None


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "spec(section): the spec section this test proves, as file.md#anchor relative to docs/spec/",
    )


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    problems = [
        f"  {item.nodeid}: {problem}"
        for item in items
        for mark in item.iter_markers("spec")
        if (problem := _problem(mark)) is not None
    ]
    if problems:
        raise pytest.UsageError("\n".join(["spec markers that don't name a section of docs/spec/:", *problems]))
