"""A slow, broken or odd reply ends in time, as a JSON error, on every phase."""
import contextlib
import io
import json
import socket
import threading
import time
import unittest
from unittest.mock import patch

from bailey import __main__ as cli
from bailey import _http
from bailey._http import ApiError, AuthError

OK = b"HTTP/1.1 200 OK\r\n"
DEADLINE = 0.3


@contextlib.contextmanager
def _server(first: bytes, then: bytes = b"", every: float = 0.02):
    """Answer each request with `first`, then drip `then` until the client goes."""
    sock = socket.create_server(("127.0.0.1", 0))
    stop = threading.Event()

    def answer(conn):
        with conn, contextlib.suppress(OSError):
            conn.recv(65536)
            conn.sendall(first)
            while then and not stop.wait(every):
                conn.sendall(then)

    def accept():
        with contextlib.suppress(OSError):
            while True:
                threading.Thread(target=answer, args=(sock.accept()[0],),
                                 daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    try:
        yield "http://127.0.0.1:%d" % sock.getsockname()[1]
    finally:
        stop.set()
        sock.close()


def _reply(body: bytes, status: bytes = b"200 OK") -> bytes:
    return (b"HTTP/1.1 " + status + b"\r\nConnection: close\r\nContent-Length: "
            + str(len(body)).encode() + b"\r\n\r\n" + body)


class TestDeadline(unittest.TestCase):
    """No phase of a reply may outlast the deadline, however alive it looks."""

    DRIPS = {
        "status line": (b"HTTP/1.1 200 ", b"a"),
        "header": (OK + b"X: ", b"a"),
        "100 Continue": (b"", b"HTTP/1.1 100 Continue\r\n\r\n"),
        "body": (OK + b"Content-Length: 99999\r\n\r\n", b" "),
        "chunk header": (OK + b"Transfer-Encoding: chunked\r\n\r\n1;", b"a"),
        "error body": (b"HTTP/1.1 400 X\r\nContent-Length: 99999\r\n\r\n", b" "),
    }

    def _call(self, url, method):
        start = time.monotonic()
        with self.assertRaises(ApiError) as ctx:
            _http.request(method, url, timeout=5, deadline=DEADLINE)
        self.assertLess(time.monotonic() - start, DEADLINE + 1.5)
        self.assertIn("deadline", str(ctx.exception))
        return str(ctx.exception)

    def test_read(self):
        for phase, (first, then) in self.DRIPS.items():
            with self.subTest(phase=phase), _server(first, then) as url:
                self._call(url, "GET")

    def test_write_says_it_may_have_happened(self):
        for phase, (first, then) in self.DRIPS.items():
            with self.subTest(phase=phase), _server(first, then) as url:
                self.assertIn("may or may not have happened",
                              self._call(url, "POST"))


class TestBrokenErrorReply(unittest.TestCase):
    def test_status_survives_a_body_that_stalls(self):
        head = b"HTTP/1.1 403 X\r\nContent-Length: 50\r\n\r\nabc"
        # The drip starts long after the client has given up on the body.
        with _server(head, b" ", every=30) as url:
            with self.assertRaises(AuthError) as ctx:
                _http.request("GET", url, timeout=0.2, max_retries=0)
        self.assertEqual(ctx.exception.status, 403)


class TestUnreadableJson(unittest.TestCase):
    """JSON that Python refuses to parse, or to print again."""

    BODIES = {
        "unclosed": b"[" * 200_000,
        **{f"nested {n}": b"[" * n + b"]" * n for n in (900, 3_000, 9_000, 200_000)},
        "long number": b"1" * 5_000,
    }

    def _run(self, reply):
        out, err = io.StringIO(), io.StringIO()
        with _server(reply) as url, \
                patch.dict("os.environ", {"BAILEY_JIRA_URL": url,
                                          "BAILEY_JIRA_TOKEN": "t"}, clear=True), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                cli.main(["jira", "get-issue", "--key", "A-1"])
            except SystemExit as exit_:
                return exit_.code, out.getvalue(), err.getvalue()
        return 0, out.getvalue(), err.getvalue()

    def test_success_reply(self):
        for name, body in self.BODIES.items():
            with self.subTest(name):
                code, out, err = self._run(_reply(body))
                if code == 0:       # this Python can handle it
                    self.assertTrue(out)
                else:
                    self.assertEqual((code, out), (1, ""))
                    self.assertEqual(json.loads(err)["exit_code"], 1)

    def test_error_reply_keeps_its_status(self):
        for name, body in self.BODIES.items():
            with self.subTest(name):
                code, _, err = self._run(_reply(body, b"404 Not Found"))
                self.assertEqual(code, 4)
                self.assertIn("404", json.loads(err)["error"])


if __name__ == "__main__":
    unittest.main()
