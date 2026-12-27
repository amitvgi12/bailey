"""Output is UTF-8 JSON whatever the locale, so a finished write never looks failed."""
import contextlib
import io
import json
import unittest
from unittest.mock import patch

from bailey import __main__ as cli

ENV = {"BAILEY_JIRA_URL": "https://jira.example.com", "BAILEY_JIRA_TOKEN": "t"}


def _comment(reply, encoding):
    """Post a comment; return the bytes written to a stdout with `encoding`."""
    raw = io.BytesIO()
    out = io.TextIOWrapper(raw, encoding=encoding)
    with patch.dict("os.environ", ENV, clear=True), \
            patch("bailey._http.request", return_value=reply), \
            contextlib.redirect_stdout(out):
        cli.main(["jira", "comment", "--key", "A-1", "--body", "x"])
        out.flush()
    return raw.getvalue()


class TestOutputEncoding(unittest.TestCase):
    def test_any_locale(self):
        reply = {"id": "9", "body": "café → 日本"}
        for encoding in ("utf-8", "latin-1", "cp1252", "ascii"):
            with self.subTest(encoding=encoding):
                sent = _comment(reply, encoding)
                self.assertEqual(json.loads(sent.decode("utf-8")), reply)
                self.assertIn("→", sent.decode("utf-8"))    # readable, not \u2192

    def test_half_a_surrogate_pair(self):
        # Valid in JSON, but UTF-8 cannot carry it.
        reply = {"id": "9", "body": "cut \ud83d"}
        self.assertEqual(json.loads(_comment(reply, "utf-8").decode("utf-8")), reply)

    def test_reply_too_deep_to_print(self):
        reply = {"id": "9"}
        for _ in range(100_000):
            reply = {"id": "9", "in": reply}
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
            _comment(reply, "utf-8")
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("too deeply", json.loads(err.getvalue())["error"])


if __name__ == "__main__":
    unittest.main()
