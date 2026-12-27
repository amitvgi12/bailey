"""Arguments and settings that are not UTF-8 are refused before anything is sent.

Python hands over such bytes as lone surrogates ("\\udce9"). JSON can carry one,
so without a check the broken character ends up in the page or the comment.
"""
import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from bailey import __main__ as cli

BAD = b"caf\xe9".decode("utf-8", "surrogateescape")     # Latin-1 bytes
ENV = {f"BAILEY_{product}_{name}": value for product in ("CONFLUENCE", "JIRA")
       for name, value in (("URL", "https://wiki.example.com"), ("TOKEN", "TOKEN-1"))}
LIVE = {"id": "1", "title": "T", "version": {"number": 7}, "results": [],
        "body": {"storage": {"value": "<p>old</p>"}}}


def _run(*argv, env=ENV):
    """Run the CLI; return (exit code, stdout, stderr, the mocked request)."""
    out, err, code = io.StringIO(), io.StringIO(), 0
    with patch.dict("os.environ", env, clear=True), \
            patch("bailey._http._open", side_effect=OSError("no network")), \
            patch("time.sleep"), \
            patch("bailey._http.request", return_value=LIVE) as req, \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            cli.main(list(argv))
        except SystemExit as exit_:
            code = exit_.code
    return code, out.getvalue(), err.getvalue(), req


class BadTextCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.body = os.path.join(tmp.name, "body.xml")
        with open(self.body, "w", encoding="utf-8") as fh:
            fh.write("<p>new</p>")


class TestArguments(BadTextCase):
    def test_every_text_argument(self):
        create = ("confluence", "create-page", "--file", self.body)
        update = ("confluence", "update-page", "--id", "1", "--file", self.body)
        for flag, command in (
                ("--cql", ("confluence", "search")),
                ("--id", ("confluence", "get-page")),
                ("--space", (*create, "--title", "T")),
                ("--title", (*create, "--space", "OPS")),
                ("--parent-id", (*create, "--space", "OPS", "--title", "T")),
                ("--title", update),
                ("--message", update),
                ("--jql", ("jira", "search")),
                ("--key", ("jira", "get-issue")),
                ("--body", ("jira", "comment", "--key", "A-1"))):
            with self.subTest(flag=flag, command=command[:2]):
                code, _, err, req = _run(*command, flag, BAD)
                self.assertEqual(code, 2)
                error = json.loads(err)
                self.assertEqual(error["exit_code"], 2)
                self.assertIn(flag + " ", error["error"])
                self.assertIn("UTF-8", error["error"])
                req.assert_not_called()

    def test_other_languages_and_emoji_are_fine(self):
        text = "café 日本 😀"
        code, _, _, req = _run("jira", "comment", "--key", "A-1", "--body", text)
        self.assertEqual(code, 0)
        self.assertEqual(req.call_args.kwargs["json_body"], {"body": text})

    def test_file_name_may_be_any_bytes(self):
        # On Linux a file name need not be UTF-8, and it is never sent.
        with patch("bailey.__main__.open", create=True,
                   side_effect=lambda *a, **k: io.StringIO("<p>x</p>")) as opened:
            code, _, _, _ = _run("confluence", "update-page", "--id", "1",
                                 "--file", BAD)
        self.assertEqual(code, 0)
        self.assertEqual(opened.call_args.args[0], BAD)


class TestSettings(BadTextCase):
    CASES = {"URL": "https://wiki.example.com/" + BAD, "EMAIL": BAD, "TOKEN": BAD,
             "CLOUD_ID": BAD}

    def test_command(self):
        for name, value in self.CASES.items():
            with self.subTest(name):
                name = "BAILEY_CONFLUENCE_" + name
                code, _, err, req = _run("confluence", "spaces",
                                         env={**ENV, name: value})
                self.assertEqual(code, 3)
                self.assertIn(name, json.loads(err)["error"])
                self.assertNotIn("caf", err)
                req.assert_not_called()

    def test_doctor(self):
        for name, value in self.CASES.items():
            with self.subTest(name):
                name = "BAILEY_CONFLUENCE_" + name
                code, out, _, _ = _run("doctor", env={**ENV, name: value})
                self.assertEqual(code, 3)
                check = json.loads(out)["confluence"]["checks"][0]
                self.assertIn(name, check["detail"])

    def test_url_with_an_unescaped_path(self):
        # Valid UTF-8, but a request line can only carry ASCII.
        env = {**ENV, "BAILEY_CONFLUENCE_URL": "https://wiki.example.com/café"}
        code, _, err, _ = _run("confluence", "spaces", env=env)
        self.assertEqual(code, 3)
        self.assertIn("BAILEY_CONFLUENCE_URL", json.loads(err)["error"])


if __name__ == "__main__":
    unittest.main()
