"""README promises: --dry-run on every mutating command, and BAILEY_READ_ONLY.

Both must keep every command from sending a write.
"""
import contextlib
import io
import json
import unittest
from unittest.mock import patch

from bailey import __main__ as cli
from bailey._auth import ClientCredentials
from bailey._http import AuthError
from bailey.jira import Jira

ENV = {f"BAILEY_{s}_{k}": v for s in ("CONFLUENCE", "JIRA")
       for k, v in (("URL", "https://wiki.example.com"), ("TOKEN", "t"))}
LIVE = {"id": "1", "title": "T", "version": {"number": 7}, "results": [], "comments": [],
        "transitions": [{"id": "31", "name": "Finish", "to": {"name": "Done"}}],
        "body": {"storage": {"value": "<p>old</p>"}}}

CLOUD_ENV = {**ENV, "BAILEY_CONFLUENCE_URL": "https://acme.atlassian.net",
             "BAILEY_JIRA_URL": "https://acme.atlassian.net"}
READS = {
    ("confluence", "get-page"): ["--id", "1"],
    ("confluence", "search"): ["--cql", "type = page"],
    ("confluence", "spaces"): [],
    ("confluence", "comments"): ["--id", "1"],
    ("jira", "get-issue"): ["--key", "OPS-1"],
    ("jira", "comments"): ["--key", "OPS-1"],
    ("jira", "transitions"): ["--key", "OPS-1"],
    ("jira", "search"): ["--jql", "project = OPS"],
}
WRITES = {
    ("confluence", "create-page"): ["--space", "OPS", "--title", "T", "--file", "-",
                                    "--parent-id", "42"],
    ("confluence", "update-page"): ["--id", "1", "--file", "-"],
    ("confluence", "comment"): ["--id", "1", "--body", "hi"],
    ("jira", "comment"): ["--key", "OPS-1", "--body", "hi"],
    ("jira", "create-issue"): ["--project", "OPS", "--type", "Task", "--summary", "S"],
    ("jira", "transition"): ["--key", "OPS-1", "--to", "Done"],
}


def _commands():
    """Every (service, command) the parser knows."""
    def choices(parser):
        return next((a.choices for a in parser._actions
                     if isinstance(a.choices, dict)), {})
    return {(service, command)
            for service, sub in choices(cli.build_parser()).items()
            for command in choices(sub) or [None]}


def _stdin(text):
    """A stdin like the real one: bytes with a text wrapper."""
    return io.TextIOWrapper(io.BytesIO(text.encode()))


def _run(argv, stdin="<p>new</p>"):
    """Run the CLI; return (stdout JSON, HTTP methods used)."""
    out = io.StringIO()
    with patch.dict("os.environ", ENV, clear=True), \
            patch("sys.stdin", _stdin(stdin)), \
            patch("bailey._http.request", return_value=LIVE) as req, \
            contextlib.redirect_stdout(out):
        cli.main(argv)
    return json.loads(out.getvalue()), [c.args[0] for c in req.call_args_list]


class TestDryRun(unittest.TestCase):
    def test_every_command_is_classified_as_read_or_write(self):
        # A new command fails here until it is listed, and so tested, above.
        # `doctor` has tests of its own that it only reads: test_doctor.py.
        self.assertEqual(_commands(), set(READS) | set(WRITES) | {("doctor", None)})

    def test_every_write_has_a_dry_run_that_sends_no_write(self):
        for command, args in WRITES.items():
            with self.subTest(command=command):
                result, methods = _run([*command, *args, "--dry-run"])
                self.assertIs(result["dry_run"], True)
                self.assertIn("would_send", result)
                self.assertLessEqual(set(methods), {"GET"})

    def test_create_page_dry_run_shows_exactly_what_is_sent(self):
        argv = ["confluence", "create-page",
                *WRITES[("confluence", "create-page")]]
        preview, methods = _run([*argv, "--dry-run"])
        self.assertEqual(methods, [])
        with patch.dict("os.environ", ENV, clear=True), \
                patch("sys.stdin", _stdin("<p>new</p>")), \
                patch("bailey._http.request", return_value=LIVE) as req, \
                contextlib.redirect_stdout(io.StringIO()):
            cli.main(argv)
        self.assertEqual(req.call_args.args[0], "POST")
        self.assertEqual(preview["would_send"], req.call_args.kwargs["json_body"])
        self.assertEqual(preview["would_send"]["ancestors"], [{"id": "42"}])


class TestReadOnly(unittest.TestCase):
    """BAILEY_READ_ONLY=1 refuses every write, whatever the token allows."""

    SPACE = {"id": "77", "key": "OPS"}

    def _run(self, argv, env, value="1"):
        """Return (exit code, stdout, stderr, requests sent)."""
        sent = []

        def server(method, url, **kw):
            sent.append((method, url))
            if "/api/v2/spaces/" in url:
                return self.SPACE
            if url.endswith(("/spaces", "/space", "/search", "/search/jql")):
                return {"results": [self.SPACE], "issues": []}
            if url.endswith("-comments"):
                return {"results": []}
            return {**LIVE, "status": "current", "spaceId": "77"}

        out, err, code = io.StringIO(), io.StringIO(), 0
        with patch.dict("os.environ", {**env, "BAILEY_READ_ONLY": value}, clear=True), \
                patch("sys.stdin", _stdin("<p>new</p>")), \
                patch("bailey._http.request", server), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                cli.main(argv)
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue(), sent

    def test_every_write_is_refused_and_nothing_is_sent(self):
        for env in (ENV, CLOUD_ENV):
            for command, args in WRITES.items():
                with self.subTest(command=command, url=env["BAILEY_JIRA_URL"]):
                    code, out, err, sent = self._run([*command, *args], env)
                    self.assertEqual((code, out), (3, ""))
                    self.assertIn("BAILEY_READ_ONLY", json.loads(err)["error"])
                    self.assertLessEqual({m for m, _ in sent}, {"GET"})

    def test_every_read_still_works(self):
        for env in (ENV, CLOUD_ENV):
            for command, args in READS.items():
                with self.subTest(command=command, url=env["BAILEY_JIRA_URL"]):
                    code, _, err, sent = self._run([*command, *args], env)
                    self.assertEqual((code, err), (0, ""))
                    self.assertTrue(sent)

    def test_dry_run_still_works(self):
        for command, args in WRITES.items():
            with self.subTest(command=command):
                code, out, _, _ = self._run([*command, *args, "--dry-run"], CLOUD_ENV)
                self.assertEqual((code, json.loads(out)["dry_run"]), (0, True))

    def test_only_a_clear_no_turns_it_off(self):
        # A typo such as "ture" must not quietly allow writes.
        argv = ["jira", "comment", "--key", "OPS-1", "--body", "hi"]
        for value in ("1", "true", "YES", "on", " 1 ", "ture", "2"):
            with self.subTest(value=value):
                self.assertEqual(self._run(argv, ENV, value)[0], 3)
        for value in ("", " ", "0", "false", "No", "off"):
            with self.subTest(value=value):
                self.assertEqual(self._run(argv, ENV, value)[0], 0)

    def test_an_undeclared_post_is_refused_by_default(self):
        # A future command is blocked until its author marks it as a read.
        with patch.dict("os.environ", {"BAILEY_READ_ONLY": "1"}), \
                patch("bailey._http.request") as req:
            for method in ("POST", "PUT", "DELETE", "PATCH"):
                with self.assertRaises(AuthError):
                    Jira("https://jira.example.com", bearer="t")._req(method, "/new")
        req.assert_not_called()

    def test_service_account_login_still_works(self):
        # The token request is a POST, but it writes nothing to Atlassian content.
        cc = ClientCredentials("id", "secret")
        with patch.dict("os.environ", {"BAILEY_READ_ONLY": "1"}), \
                patch("bailey._http.request", side_effect=[
                    {"access_token": "AT", "expires_in": 3600}, {"id": "1"}]):
            self.assertEqual(Jira("https://api.atlassian.com/ex/jira/x",
                                  oauth=cc).get_issue("OPS-1"), {"id": "1"})


if __name__ == "__main__":
    unittest.main()
