"""The deployment docs state the requirements and show the configurations CI runs.

`docs/deployment.md` is the page backends.md and security.md call "the deployment docs".
Its nginx and Caddy blocks are `tests/proxies/`, byte for byte, which the proxy tests run
(tests/browser/test_proxies.py), so the docs are verified by deploying from them.
"""

from __future__ import annotations

import math
import re
from pathlib import Path

import pytest

from django_live_fragments import conf
from django_live_fragments import stream
from tests.conformance import FENCE
from tests.conformance import HEADING
from tests.conformance import LINK_TARGET
from tests.conformance import anchors
from tests.conformance import prose_lines

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "docs" / "deployment.md"
README = ROOT / "README.md"
SPEC = ROOT / "docs" / "spec"
PROXIES = ROOT / "tests" / "proxies"

MUST_PROVIDE = "backends.md#what-the-bus-and-the-database-must-provide"
PER_IP = "security.md#a-limit-on-concurrent-streams"
DEPLOYMENT = "acceptance.md#compatibility"
STREAM_MAX_AGE = "settings.md#settings"

# The limit the docs give, which tests/browser/test_proxies.py also opens streams up to.
STREAMS_PER_IP = 50
# The bullets of backends.md#what-the-bus-and-the-database-must-provide.
REQUIREMENTS = 4
# What only each requirement says: the eviction policies are easy to swap.
PHRASES = {
    "A refresh reads committed data": re.compile(r"Route fragment reads to the primary, or to replicas that never lag"),
    "One bus per project": re.compile(r"ignore the database number in `BACKEND_URL`"),
    "No eviction of the package's keys": re.compile(
        r"`volatile-\*` eviction policy evicts exactly those\s+keys"
        r".*`allkeys-\*` policy can also evict the\s+marker `lf:alive`"
        r".*maxmemory-policy noeviction",
        re.DOTALL,
    ),
    "No cluster mode": re.compile(r"`MGET`.*Cluster refuses.*Use a single server", re.DOTALL),
}
# What only the private bus says: each of its three measures, and the ACL user's line.
PRIVATE_BUS = {
    "credentials": re.compile(
        r"a password \(`requirepass`\), or an ACL user limited to the package's keys and\s+channels, `lf:\*`"
    ),
    "tls": re.compile(r"TLS between hosts: `rediss://` or `valkeys://`"),
    "network": re.compile(r"no port published beyond the app's network"),
}
# The ACL user the docs give, which tests/bus/test_bus_acl.py creates on each server.
ACL_USER = re.compile(r"^user lf on >CHANGE-ME (?P<rules>.+)$")
ACL_RULES = (
    "resetkeys ~lf:* resetchannels &lf:* +@all -@dangerous -@scripting -scan -randomkey -pubsub -client|tracking"
)
# The policy the docs give, which tests/browser/test_csp.py serves the probe page under.
POLICY = "Content-Security-Policy: connect-src 'self'; script-src 'self'"
# The elements tests/browser/test_csp.py injects, each of which stops live updates.
SHADOWING = ('<form name="querySelectorAll">', '<object id="querySelectorAll">')
BOLD_LEAD = re.compile(r"- \*\*(?P<lead>[^*]+?)\.\*\*")


def _text() -> str:
    assert PAGE.is_file(), "docs/deployment.md is missing"
    return PAGE.read_text(encoding="utf-8")


def _headings() -> list[str]:
    return [match["title"] for _, line in prose_lines(_text()) if (match := HEADING.fullmatch(line))]


def blocks(info: str, page: Path = PAGE) -> list[str]:
    """The content of each fenced block of `page` whose info string is `info`."""
    found: list[str] = []
    lines: list[str] | None = None
    fence = ""
    for line in page.read_text(encoding="utf-8").splitlines(keepends=True):
        if lines is None:
            if (match := FENCE.match(line)) and line.strip()[len(match["fence"]) :] == info:
                lines, fence = [], match["fence"]
        elif line.strip() == fence:
            found.append("".join(lines))
            lines = None
        elif lines is not None:
            lines.append(line)
    return found


def _rows(path: Path, name: str) -> list[str]:
    """The table rows of a Markdown file whose first cell is `name`."""
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line.startswith(f"| {name} |")]


def _section(path: Path, heading: str) -> str:
    """The text of the `## heading` section of a Markdown file."""
    text = path.read_text(encoding="utf-8")
    start = text.index(f"\n## {heading}\n")
    end = text.find("\n## ", start + 1)
    return text[start : end if end != -1 else None]


@pytest.mark.spec(MUST_PROVIDE)
def test_the_deployment_docs_state_each_bus_and_database_requirement() -> None:
    leads = BOLD_LEAD.findall(_section(SPEC / "backends.md", "What the bus and the database must provide"))
    headings = _headings()

    assert len(leads) == REQUIREMENTS
    assert [lead for lead in leads if lead not in headings] == []
    assert {lead: _subsection(lead) for lead in leads} == {
        lead: _subsection(lead) for lead, phrase in PHRASES.items() if phrase.search(_subsection(lead))
    }


def _subsection(heading: str) -> str:
    """The text of the page's `### heading` section."""
    text = _text()
    start = text.index(f"\n### {heading}\n")
    end = min(found for mark in ("\n## ", "\n### ") if (found := text.find(mark, start + 1)) != -1)
    return text[start:end]


@pytest.mark.spec(DEPLOYMENT)
@pytest.mark.parametrize(("info", "file"), [("nginx", "nginx.conf"), ("caddyfile", "Caddyfile")])
def test_the_proxy_configuration_is_the_one_ci_runs(info: str, file: str) -> None:
    assert blocks(info) == [(PROXIES / file).read_text(encoding="utf-8")]


@pytest.mark.spec(PER_IP)
def test_nginx_limits_streams_per_ip_and_nothing_else() -> None:
    config = (PROXIES / "nginx.conf").read_text(encoding="utf-8")
    zone = re.search(r"^limit_conn_zone \$binary_remote_addr zone=(?P<zone>\w+):\w+;$", config, re.MULTILINE)
    assert zone
    locations = dict(re.findall(r"^    location (\S+) \{\n(.*?)^    \}", config, re.MULTILINE | re.DOTALL))

    assert f"limit_conn {zone['zone']} {STREAMS_PER_IP};" in locations["/_live/stream/"]
    assert "limit_conn " not in locations["/"]
    assert config.count("limit_conn ") == 1


@pytest.mark.spec(PER_IP)
def test_the_docs_say_where_caddy_gets_a_per_ip_limit() -> None:
    (section,) = [title for title in _headings() if title == "A limit on streams per IP"]
    text = _section(PAGE, section)

    assert "limit_conn" in text
    assert "caddy-ratelimit" in text
    # Behind a load balancer, nginx sees one address unless it reads the client's.
    assert "real_ip_header X-Forwarded-For" in text


@pytest.mark.spec(DEPLOYMENT)
@pytest.mark.parametrize(
    ("proxy", "snippet"),
    [
        ("nginx", "location /static/ {\n    alias /path/to/STATIC_ROOT/;\n}\n"),
        ("Caddy", "handle_path /static/* {\n\troot * /path/to/STATIC_ROOT\n\tfile_server\n}\n"),
    ],
)
def test_the_docs_say_how_the_proxy_serves_static_files(proxy: str, snippet: str) -> None:
    # The proxies CI runs pass `/static/` to the test project, which serves it itself.
    assert f"```\n{snippet}```\n" in _section(PAGE, proxy)


@pytest.mark.spec(STREAM_MAX_AGE)
def test_the_lifetime_of_a_stream_in_the_docs_follows_the_default() -> None:
    longest = conf.Settings().STREAM_MAX_AGE * stream.ROTATE_SPREAD[1] + stream.ROTATE_GRACE

    # Cloud Run's request timeout, which counts the connect too. In tens: the least timeout that
    # outlasts the default's streams, and the largest STREAM_MAX_AGE whose streams end within it.
    cloud_run = 300
    enough = math.ceil((longest + conf.CONNECT_TIMEOUT) / 10) * 10
    fits = math.floor((cloud_run - conf.CONNECT_TIMEOUT - stream.ROTATE_GRACE) / stream.ROTATE_SPREAD[1] / 10) * 10
    page = " ".join(_section(PAGE, "`STREAM_MAX_AGE` and the platform's request timeout").split())
    (spec,) = _rows(SPEC / "settings.md", "`STREAM_MAX_AGE`")
    (reference,) = _rows(ROOT / "docs" / "reference.md", "`STREAM_MAX_AGE`")

    assert f"{longest:,.0f} s" in page
    for text in (page, spec, reference):
        assert f"{cloud_run} s" in text
        assert f"to {enough:,} s or more" in text
        assert f"`STREAM_MAX_AGE` to {fits} or less" in text


@pytest.mark.spec(DEPLOYMENT)
def test_every_link_in_the_deployment_docs_resolves() -> None:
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


def acl_rules() -> str:
    """The rules of the ACL user the docs give, after its name and password."""
    (block,) = [block for block in blocks("") if ACL_USER.match(block)]
    match = ACL_USER.match(block.strip())
    assert match
    return match["rules"]


def policy() -> str:
    """The value of the Content-Security-Policy header the docs give."""
    (block,) = blocks("http")
    name, _, value = block.strip().partition(": ")
    assert name == "Content-Security-Policy"
    return value


def test_the_docs_require_a_private_bus_with_a_password() -> None:
    headings = _headings()
    text = _subsection("A private bus with a password")

    assert headings[headings.index("One bus per project") + 1] == "A private bus with a password"
    assert {name: bool(phrase.search(text)) for name, phrase in PRIVATE_BUS.items()} == dict.fromkeys(PRIVATE_BUS, True)
    assert acl_rules() == ACL_RULES
    assert f"user lf on >CHANGE-ME {ACL_RULES}" in text
    # The threat model's bus bullet points here.
    assert "(deployment.md#a-private-bus-with-a-password)" in (ROOT / "docs" / "threat-model.md").read_text(
        encoding="utf-8"
    )


def test_the_docs_give_a_content_security_policy() -> None:
    text = _section(PAGE, "A Content Security Policy")

    assert f"```http\n{POLICY}\n```" in text
    assert policy() == POLICY.partition(": ")[2]
    assert re.search(r"strips\s+`name`\s+attributes,\s+and\s+`id`\s+from\s+`<object>`", text)
    # connect-src covers requests from scripts, not images or forms (tests/browser/test_csp.py).
    assert re.search(r"refuses\s+a\s+fetch,\s+an\s+XHR\s+or\s+an\s+EventSource\s+to\s+any\s+other\s+origin", text)
    assert re.search(r"not\s+an\s+image\s+or\s+a\s+form\.", text)
    assert [element for element in SHADOWING if f"`{element}`" not in text] == []
    # A shadowed readyState doesn't stop the client, which starts on `load` instead.
    assert "readyState" not in text
    assert re.search(r"`hx-on`.*`'unsafe-eval'`", text, re.DOTALL)
    assert "`STATIC_URL`" in text
    assert "(spec/client.md#subscribing)" in text


@pytest.mark.spec(PER_IP)
def test_the_caddy_example_says_it_has_no_stream_limit() -> None:
    comments = " ".join(
        line.strip().lstrip("#").strip()
        for line in (PROXIES / "Caddyfile").read_text(encoding="utf-8").splitlines()
        if line.strip().startswith("#")
    )

    assert "Unlike the nginx example, this sets no limit on open streams per client address" in comments
    assert '"A limit on streams per IP"' in comments
    assert "A limit on streams per IP" in _headings()


def test_the_readme_says_when_to_set_a_small_stream_max_age() -> None:
    longest = conf.Settings().STREAM_MAX_AGE * stream.ROTATE_SPREAD[1] + stream.ROTATE_GRACE
    text = _section(README, "Quick start")
    (paragraph,) = [part for part in text.split("\n\n") if "timing of a change" in part]

    assert "set a small `STREAM_MAX_AGE`" in paragraph
    assert f"up to {longest:,.0f} s at the default" in paragraph
    assert "docs/threat-model.md#a-revoked-user)" in paragraph
