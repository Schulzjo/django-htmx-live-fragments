"""`HttpStream`, the harness's reader of a stream over HTTP, against a server that resets it."""

import socket
import struct
import threading

import pytest

from tests.sse import HttpStream

FRAME = b"id: 1\nevent: heartbeat\ndata:\n\n"
HEADERS = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"


def test_a_reset_connection_ends_the_stream() -> None:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        sent = threading.Event()
        read = threading.Event()

        def serve() -> None:
            connection, _ = listener.accept()
            connection.recv(4096)
            connection.sendall(HEADERS + f"{len(FRAME):x}\r\n".encode() + FRAME + b"\r\n")
            sent.set()
            read.wait(5)
            # A zero linger time closes with a reset, as a crashed or killed server does.
            connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            connection.close()

        server = threading.Thread(target=serve, daemon=True)
        server.start()
        with HttpStream(f"http://127.0.0.1:{port}/stream/?f=a") as stream:
            assert sent.wait(5)
            assert stream.frame().event == "heartbeat"
            read.set()
            with pytest.raises(EOFError):
                stream.frame()
        server.join(5)
