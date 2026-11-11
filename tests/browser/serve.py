"""Serves the test project with uvicorn for the browser tests: `python -m tests.browser.serve`.

The server binds a port of its own choosing and prints it once it accepts connections, so
no other process can take the port between choosing and binding. It exits when its stdin
closes, which is when the pytest process that started it is gone, however that ended.
"""

import os
import socket
import sys
import threading

import uvicorn


class Server(uvicorn.Server):
    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        if self.started and sockets:
            print(sockets[0].getsockname()[1], flush=True)  # noqa: T201


def _exit_when_stdin_closes() -> None:
    sys.stdin.read()
    os._exit(0)


def main() -> None:
    threading.Thread(target=_exit_when_stdin_closes, daemon=True).start()
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    Server(uvicorn.Config("tests.project.asgi:application", log_level="warning")).run(sockets=[listener])


if __name__ == "__main__":
    main()
