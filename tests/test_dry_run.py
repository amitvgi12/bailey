"""README promise: --dry-run on every mutating command, and it sends no write."""
import contextlib
import io
import json
import unittest
from unittest.mock import patch

from bailey import __main__ as cli

ENV = {f"BAILEY_{s}_{k}": v for s in ("CONFLUENCE", "JIRA")
       for k, v in (("URL", "https://wiki.example.com"), ("TOKEN", "t"))}
LIVE = {"id": "1", "title": "T", "version": {"number": 7},
        "body": {"storage": {"value": "<p>old</p>"}}}

READS = {("confluence", "get-page"), ("confluence", "search"),
         ("confluence", "spaces"), ("jira", "get-issue"), ("jira", "search")}
WRITES = {
    ("confluence", "create-page"): ["--space", "OPS", "--title", "T", "--file", "-",
                                    "--parent-id", "42"],
    ("confluence", "update-page"): ["--id", "1", "--file", "-"],
    ("jira", "comment"): ["--key", "OPS-1", "--body", "hi"],
}


def _commands():
    """Every (service, command) the parser knows."""
    def choices(parser):
        return next(a.choices for a in parser._actions if isinstance(a.choices, dict))
    return {(service, command)
            for service, sub in choices(cli.build_parser()).items()
            for command in choices(sub)}


def _run(argv, stdin="<p>new</p>"):
    """Run the CLI; return (stdout JSON, HTTP methods used)."""
    out = io.StringIO()
    with patch.dict("os.environ", ENV, clear=True), \
            patch("sys.stdin", io.StringIO(stdin)), \
            patch("bailey._http.request", return_value=LIVE) as req, \
            contextlib.redirect_stdout(out):
        cli.main(argv)
    return json.loads(out.getvalue()), [c.args[0] for c in req.call_args_list]


class TestDryRun(unittest.TestCase):
    def test_every_command_is_classified_as_read_or_write(self):
        # A new command fails here until it is listed, and so tested, above.
        self.assertEqual(_commands(), READS | set(WRITES))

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
                patch("sys.stdin", io.StringIO("<p>new</p>")), \
                patch("bailey._http.request", return_value=LIVE) as req, \
                contextlib.redirect_stdout(io.StringIO()):
            cli.main(argv)
        self.assertEqual(req.call_args.args[0], "POST")
        self.assertEqual(preview["would_send"], req.call_args.kwargs["json_body"])
        self.assertEqual(preview["would_send"]["ancestors"], [{"id": "42"}])


if __name__ == "__main__":
    unittest.main()
