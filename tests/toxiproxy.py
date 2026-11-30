"""Toxiproxy between a test and a server: proxies made, and faults injected, through its HTTP API.

Toxiproxy runs in `compose.yaml` and in CI's bus job, its API at the URL
`LF_TEST_TOXIPROXY` names. Every proxy listens inside its container on one of
`PROXY_PORTS`, which both publish one to one on the API's host. A proxy reaches a bus
server by its service name, and a worker on the API's host as `HOST`, which compose and CI
map to that host (`tests/workers.py` says which address a worker binds for it).
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

VARIABLE = "LF_TEST_TOXIPROXY"
# Exactly the ports compose.yaml and ci.yml publish.
PROXY_PORTS = range(16400, 16410)
# The proxies the tests make, and remove at the start of a run if a killed one left any.
PREFIX = "lf-test-"
HOST = "host.docker.internal"
SECONDS = 5


class ToxiproxyError(Exception):
    pass


class Toxiproxy:
    def __init__(self, url: str) -> None:
        self.url = url.rstrip("/")
        self.host = urlsplit(self.url).hostname or "127.0.0.1"

    def request(self, method: str, path: str, body: object = None) -> Any:
        data = None if body is None else json.dumps(body).encode()
        # The URL is the test environment's `LF_TEST_TOXIPROXY`.
        request = urllib.request.Request(  # noqa: S310
            self.url + path, data=data, method=method, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(request, timeout=SECONDS) as response:  # noqa: S310
                content = response.read()
        except urllib.error.HTTPError as error:
            with error:
                message = f"Toxiproxy: {method} {path}: {error.code} {error.read().decode(errors='replace')}"
            raise ToxiproxyError(message) from error
        return json.loads(content) if content else None

    def create(self, upstream: str) -> Proxy:
        """A new proxy to `upstream` (`host:port` as Toxiproxy's container reaches it)."""
        used = {int(proxy["listen"].rpartition(":")[2]) for proxy in self.request("GET", "/proxies").values()}
        port = next((port for port in PROXY_PORTS if port not in used), None)
        if port is None:
            message = f"Toxiproxy: every port of {PROXY_PORTS} has a proxy"
            raise ToxiproxyError(message)
        name = f"{PREFIX}{uuid.uuid4().hex[:8]}"
        self.request("POST", "/proxies", {"name": name, "listen": f"0.0.0.0:{port}", "upstream": upstream})
        return Proxy(self, name, self.host, port)

    def delete(self, proxy: Proxy) -> None:
        """Removes the proxy, which closes every connection through it."""
        self.request("DELETE", f"/proxies/{proxy.name}")

    def remove_leftovers(self) -> None:
        for name in self.request("GET", "/proxies"):
            if name.startswith(PREFIX):
                self.request("DELETE", f"/proxies/{name}")


@dataclass(frozen=True)
class Proxy:
    api: Toxiproxy
    name: str
    host: str
    port: int

    def url_for(self, url: str) -> str:
        """`url`, with its host and port replaced by this proxy's."""
        parts = urlsplit(url)
        userinfo, at, _ = parts.netloc.rpartition("@")
        return parts._replace(netloc=f"{userinfo}{at}{self.host}:{self.port}").geturl()

    def stall(self) -> None:
        """Connections are accepted, open ones stay open, and nothing passes either way."""
        for stream in ("upstream", "downstream"):
            self._add(f"stall-{stream}", "timeout", stream, timeout=0)

    def reset(self) -> None:
        """Every connection ends as soon as data arrives on it from the client, before the
        server sees it. Toxiproxy sends a TCP reset; through Docker's published port the
        client sees the connection closed."""
        self._add("reset", "reset_peer", "upstream", timeout=0)

    def latency(self, milliseconds: int, stream: str = "downstream") -> None:
        """Every reply is held for `milliseconds`, or with `stream="upstream"` every command."""
        self._add(f"latency-{stream}", "latency", stream, latency=milliseconds, jitter=0)

    def slice(self, size: int, milliseconds: int) -> None:
        """What the server sends arrives in pieces of `size` bytes, `milliseconds` apart."""
        self._add("slicer", "slicer", "downstream", average_size=size, size_variation=0, delay=milliseconds * 1000)

    def down(self) -> None:
        """Every connection is closed, and a new one ends before it is answered."""
        self.api.request("POST", f"/proxies/{self.name}", {"enabled": False})

    def up(self) -> None:
        self.api.request("POST", f"/proxies/{self.name}", {"enabled": True})

    def heal(self) -> None:
        """Every toxic removed, and the proxy up."""
        for toxic in self.api.request("GET", f"/proxies/{self.name}/toxics"):
            self.api.request("DELETE", f"/proxies/{self.name}/toxics/{toxic['name']}")
        self.up()

    def _add(self, name: str, kind: str, stream: str, **attributes: int) -> None:
        body = {"name": name, "type": kind, "stream": stream, "toxicity": 1.0, "attributes": attributes}
        self.api.request("POST", f"/proxies/{self.name}/toxics", body)
