"""--file: a body bailey cannot read is a JSON error, and nothing is sent."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from bailey import __main__ as cli

ENV = {"BAILEY_CONFLUENCE_URL": "https://wiki.example.com",
       "BAILEY_CONFLUENCE_TOKEN": "t"}
LIVE = {"id": "1", "title": "T", "version": {"number": 7},
        "body": {"storage": {"value": "<p>old</p>"}}}
WRITES = (["create-page", "--space", "OPS", "--title", "T"],
          ["update-page", "--id", "1"])


def _stdin(data: bytes, encoding: str = "utf-8", errors: str = "strict"):
    """A stdin holding `data`, decoded the way a locale would set it up."""
    return io.TextIOWrapper(io.BytesIO(data), encoding=encoding, errors=errors)


class TestBodyFile(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def _file(self, data: bytes) -> str:
        path = os.path.join(self.dir, "body.xml")
        with open(path, "wb") as fh:
            fh.write(data)
        return path

    def _run(self, command, file, stdin=None):
        """Run the CLI; return (exit code, stderr, the mocked request)."""
        err = io.StringIO()
        with patch.dict("os.environ", ENV, clear=True), \
                patch("sys.stdin", stdin), \
                patch("bailey._http.request", return_value=LIVE) as req, \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(err):
            try:
                cli.main(["confluence", *command, "--file", file])
            except SystemExit as exit_:
                return exit_.code, err.getvalue(), req
        return 0, err.getvalue(), req

    def _assert_refused(self, file, says, stdin=lambda: None):
        for command in WRITES:
            with self.subTest(command=command[0]):
                code, err, req = self._run(command, file, stdin())
                self.assertEqual(code, 2)
                error = json.loads(err)
                self.assertEqual(error["exit_code"], 2)
                self.assertIn("--file", error["error"])
                self.assertIn(says, error["error"])
                req.assert_not_called()

    def _assert_sent(self, file, body, stdin=lambda: None):
        for command in WRITES:
            with self.subTest(command=command[0]):
                code, _, req = self._run(command, file, stdin())
                self.assertEqual(code, 0)
                payload = req.call_args.kwargs["json_body"]
                self.assertEqual(payload["body"]["storage"]["value"], body)

    def test_missing_file(self):
        path = os.path.join(self.dir, "nope.xml")
        self._assert_refused(path, "nope.xml")

    def test_directory(self):
        self._assert_refused(self.dir, os.path.basename(self.dir))

    @unittest.skipIf(os.name == "nt" or getattr(os, "geteuid", lambda: 0)() == 0,
                     "needs a user that file permissions apply to")
    def test_file_without_read_permission(self):
        path = self._file(b"<p>x</p>")
        os.chmod(path, 0)
        self._assert_refused(path, "ermission")

    def test_file_that_is_not_utf8(self):
        self._assert_refused(self._file(b"<p>\xff</p>"), "UTF-8")

    def test_empty_file_name(self):
        # An unset shell variable: update-page used to save the old body again.
        self._assert_refused("", "''")

    def test_closed_stdin(self):
        self._assert_refused("-", "stdin")

    def test_stdin_that_is_not_utf8(self):
        # The C locale decodes with surrogateescape, which hides the bad byte.
        for errors in ("strict", "surrogateescape"):
            with self.subTest(errors=errors):
                self._assert_refused(
                    "-", "UTF-8",
                    stdin=lambda: _stdin(b"<p>\xff</p>", errors=errors))

    def test_empty_body(self):
        # A failed command piped into bailey used to blank the page and exit 0.
        for data in (b"", b"\n", b" \r\n\t"):
            with self.subTest(data=data, source="file"):
                self._assert_refused(self._file(data), "empty")
            with self.subTest(data=data, source="stdin"):
                self._assert_refused("-", "empty", stdin=lambda: _stdin(data))

    def test_utf8_text_is_sent_unchanged(self):
        self._assert_sent(self._file("<p>é</p>\n".encode()), "<p>é</p>\n")

    def test_stdin_is_utf8_whatever_the_locale(self):
        for encoding in ("utf-8", "latin-1", "cp1252"):
            with self.subTest(encoding=encoding):
                self._assert_sent(
                    "-", "<p>é</p>",
                    stdin=lambda: _stdin("<p>é</p>".encode(), encoding))


if __name__ == "__main__":
    unittest.main()
