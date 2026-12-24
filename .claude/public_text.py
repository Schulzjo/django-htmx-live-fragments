"""Keeps references to local-only material out of text other people read.

`.plans/`, `.reviews/`, the reviewer's memory, mutmut's `mutants/` and the IDs of the
ledger and the assumption register (`F-078`, `A-108`, `Q-003`) exist on the maintainer's
machine only. Text that goes public (an issue, a PR description,
which becomes a commit message, a tracked file outside AGENTS.md and `.claude/`) names none
of them: it says what the evidence showed instead.

    python3 .claude/public_text.py check [FILE ...]   # stdin when no file; exit 1 on a hit
    python3 .claude/public_text.py issue-body FILE    # a phase file, as its issue's body

`issue-body` drops the file's heading and status lines and every bullet that starts with
`Seeds:` or `Local:` (with its nested lines): those carry the local references a phase
file keeps for the sessions that build it. It prints nothing and exits 1 when a local
reference is left elsewhere. Standard library only: CI runs it with the system Python.
"""

# A standalone script, run by path: `.claude/` is no package.
# ruff: noqa: INP001

import re
import sys
from pathlib import Path

LOCAL = re.compile(
    r"(?<![\w/])\.(?:plans|reviews[\w-]*)\b"  # .plans/, .reviews/, .reviews-run1/
    r"|\.claude/(?:agent-memory|settings\.local\.json)"
    r"|(?<![\w/.])mutants/"
    r"|\b[AFQ]-\d{3}\b"  # ledger findings, assumptions, open questions
)
_LOCAL_BULLET = re.compile(r"^(\s*)- (?:\*\*)?(?:Seeds|Local):")
_STATUS = re.compile(r"^(?:Issue: #\d+|Base: \S+|Revise before posting.*)$")


def hits(text: str, name: str) -> list[str]:
    return [
        f"{name}:{number}: {line.strip()}" for number, line in enumerate(text.splitlines(), 1) if LOCAL.search(line)
    ]


def issue_body(text: str) -> str:
    lines = text.splitlines()
    if lines and lines[0].startswith("# "):
        lines = lines[1:]
    kept: list[str] = []
    dropping_deeper_than: int | None = None
    for line in lines:
        indent = len(line) - len(line.lstrip())
        if dropping_deeper_than is not None:
            if line.strip() and indent > dropping_deeper_than:
                continue
            dropping_deeper_than = None
        if match := _LOCAL_BULLET.match(line):
            dropping_deeper_than = len(match.group(1))
            continue
        if _STATUS.match(line):
            continue
        kept.append(line)
    body = "\n".join(kept).strip("\n") + "\n"
    return re.sub(r"\n{3,}", "\n\n", body)


def main(argv: list[str]) -> int:
    command, paths = (argv[0], argv[1:]) if argv else ("", [])
    if command == "check":
        found: list[str] = []
        for path in paths or ["-"]:
            text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
            found += hits(text, "stdin" if path == "-" else path)
        if found:
            sys.stdout.write("Local-only references in public text (say what they showed instead):\n")
            sys.stdout.write("".join(f"{hit}\n" for hit in found))
            return 1
        return 0
    if command == "issue-body" and len(paths) == 1:
        body = issue_body(Path(paths[0]).read_text(encoding="utf-8"))
        if found := hits(body, f"{paths[0]} (as posted)"):
            sys.stderr.write("".join(f"{hit}\n" for hit in found))
            return 1
        sys.stdout.write(body)
        return 0
    sys.stderr.write(__doc__ or "")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
