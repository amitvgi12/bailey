"""Comments, new issues and status changes: complete, confirmed and guarded."""
import contextlib
import io
import json
import unittest
from unittest.mock import patch

from bailey import __main__ as cli
from bailey._http import ApiError, NotFoundError, _extract_message

CLOUD = "https://acme.atlassian.net"
DATA_CENTER = "https://atlassian.example.com"


def _run(argv, server, base=CLOUD):
    """Return (exit code, stdout JSON or None, error text)."""
    env = {f"BAILEY_{p}_{k}": v for p in ("CONFLUENCE", "JIRA")
           for k, v in (("URL", base), ("TOKEN", "TOKEN-1"))}
    out, err, code = io.StringIO(), io.StringIO(), 0
    with patch.dict("os.environ", env, clear=True), \
            patch("bailey._http.request", server), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            cli.main(list(argv))
        except SystemExit as exit_:
            code = exit_.code
    error = json.loads(err.getvalue())["error"] if err.getvalue() else ""
    return code, json.loads(out.getvalue() or "null"), error


class Server:
    """Answers from a table of path endings, and records what was sent."""

    def __init__(self, replies):
        self.replies, self.sent = replies, []

    def __call__(self, method, url, *, params=None, json_body=None, **_):
        self.sent.append((method, url, params, json_body))
        for (verb, ending), reply in self.replies.items():
            if method == verb and url.endswith(ending):
                if isinstance(reply, Exception):
                    raise reply
                return reply.pop(0) if isinstance(reply, list) else reply
        raise NotFoundError(f"HTTP 404: {method} {url}")

    def writes(self):
        return [(m, u, b) for m, u, _, b in self.sent if m != "GET"]


def _v2(cid, text, **extra):
    return {"id": cid, "status": "current", **extra,
            "version": {"authorId": "acc-1", "createdAt": "2026-12-01T10:00:00Z"},
            "body": {"storage": {"value": f"<p>{text}</p>"}}}


class TestReadPageComments(unittest.TestCase):
    ARGV = ("confluence", "comments", "--id", "1")

    def _cloud(self):
        return {
            ("GET", "/pages/1/footer-comments"): {"results": [_v2("10", "Wrong port")]},
            ("GET", "/footer-comments/10/children"):
                {"results": [_v2("11", "Fixed", parentCommentId="10")]},
            ("GET", "/footer-comments/11/children"): {"results": []},
            ("GET", "/pages/1/inline-comments"): {"results": [_v2(
                "20", "Is this <del>true</del>?", resolutionStatus="open",
                properties={"inlineOriginalSelection": "port 5432"})]},
            ("GET", "/inline-comments/20/children"): {"results": []}}

    def test_cloud_lists_page_and_inline_comments_with_replies(self):
        code, reply, _ = _run(self.ARGV, Server(self._cloud()))
        self.assertEqual(code, 0)
        self.assertEqual(reply["results"], [
            {"id": "10", "kind": "footer", "author": "acc-1",
             "when": "2026-12-01T10:00:00Z", "text": "Wrong port"},
            {"id": "11", "kind": "footer", "reply_to": "10", "author": "acc-1",
             "when": "2026-12-01T10:00:00Z", "text": "Fixed"},
            {"id": "20", "kind": "inline", "author": "acc-1",
             "when": "2026-12-01T10:00:00Z", "text": "Is this ~~true~~?",
             "about": "port 5432", "resolution": "open"}])
        self.assertNotIn("warnings", reply)

    def test_limit_counts_every_comment(self):
        code, reply, _ = _run([*self.ARGV, "--limit", "2"], Server(self._cloud()))
        self.assertEqual([c["id"] for c in reply["results"]], ["10", "11"])
        self.assertIn("--limit", reply["warnings"][0])

    def test_blog_post(self):
        replies = {("GET", "/blogposts/1" + url.partition("/pages/1")[2]) if "/pages/" in url
                   else (verb, url): reply for (verb, url), reply in self._cloud().items()}
        code, reply, _ = _run(self.ARGV, Server(replies))
        self.assertEqual((code, len(reply["results"])), (0, 3))

    def test_missing_page_is_not_an_empty_list(self):
        self.assertEqual(_run(self.ARGV, Server({}))[0], 4)
        self.assertEqual(_run(self.ARGV, Server({}), DATA_CENTER)[0], 4)

    def test_a_comment_that_answers_itself_does_not_loop(self):
        replies = self._cloud()
        replies[("GET", "/footer-comments/11/children")] = {"results": [_v2("10", "x")]}
        code, reply, _ = _run(self.ARGV, Server(replies))
        self.assertEqual((code, len(reply["results"])), (0, 3))

    def test_comment_id_that_would_change_the_url(self):
        server = Server({("GET", "/pages/1/footer-comments"):
                         {"results": [_v2("../../spaces", "x")]}})
        self.assertEqual(_run(self.ARGV, server)[0], 1)
        self.assertEqual(len(server.sent), 1)

    def test_what_the_text_leaves_out_is_reported_with_the_comment(self):
        replies = self._cloud()
        replies[("GET", "/pages/1/footer-comments")] = {"results": [
            _v2("10", '<ac:image><ri:attachment ri:filename="a.png" /></ac:image>')]}
        (warning,) = _run(self.ARGV, Server(replies))[1]["warnings"]
        self.assertIn("comment 10: ", warning)
        self.assertIn("1 image", warning)

    def test_data_center(self):
        comment = {"id": "10", "history": {"createdBy": {"displayName": "Asha"},
                                           "createdDate": "2026-12-01"},
                   "body": {"storage": {"value": "<p>Hi</p>"}},
                   "extensions": {"location": "inline", "resolution": {"status": "open"},
                                  "inlineProperties": {"originalSelection": "port"}},
                   "ancestors": [{"id": "9"}]}
        server = Server({("GET", "/content/1/child/comment"): {"results": [comment]}})
        code, reply, _ = _run(self.ARGV, server, DATA_CENTER)
        self.assertEqual(reply["results"], [
            {"id": "10", "kind": "inline", "reply_to": "9", "author": "Asha",
             "when": "2026-12-01", "text": "Hi", "about": "port", "resolution": "open"}])
        self.assertEqual(server.sent[0][2]["depth"], "all")


class TestAddPageComment(unittest.TestCase):
    ARGV = ("confluence", "comment", "--id", "1", "--body", "a < b\nnext & last\n\nnew")
    HTML = "<p>a &lt; b<br />next &amp; last</p><p>new</p>"

    def test_text_is_escaped_and_sent_once(self):
        for base, path, payload in (
                (CLOUD, "/wiki/api/v2/footer-comments", {
                    "pageId": "1",
                    "body": {"representation": "storage", "value": self.HTML}}),
                (DATA_CENTER, "/rest/api/content", {
                    "type": "comment", "container": {"id": "1", "type": "page"},
                    "body": {"storage": {"representation": "storage",
                                         "value": self.HTML}}})):
            with self.subTest(base=base):
                server = Server({("POST", path): {"id": "50"}})
                code, reply, _ = _run(self.ARGV, server, base)
                self.assertEqual((code, reply["id"]), (0, "50"))
                self.assertEqual(server.writes(), [("POST", base + path, payload)])
                code, preview, _ = _run([*self.ARGV, "--dry-run"], Server({}), base)
                self.assertEqual(preview["would_send"], payload)

    def test_unconfirmed_or_empty(self):
        server = Server({("POST", "/footer-comments"): {}})
        self.assertEqual(_run(self.ARGV, server)[0], 1)
        for body in ("", " \n"):
            for argv in (self.ARGV[:4], ("jira", "comment", "--key", "OPS-1")):
                server = Server({})
                self.assertEqual(_run([*argv, "--body", body], server)[0], 2)
                self.assertEqual(server.sent, [])


class TestReadIssueComments(unittest.TestCase):
    def test_every_page_of_comments(self):
        def comment(i):
            return {"id": str(i), "body": f"c{i}", "created": "2026-12-01",
                    "author": {"displayName": "Asha", "avatarUrls": {"48x48": "x"}}}

        def server(method, url, *, params=None, **_):
            assert url.endswith("/rest/api/2/issue/OPS-1/comment"), url
            start = params.get("startAt", 0)
            return {"startAt": start, "total": 130, "comments":
                    [comment(i) for i in range(start, min(start + 50, 130))]}
        for base in (CLOUD, DATA_CENTER):
            argv = ("jira", "comments", "--key", "OPS-1")
            code, reply, _ = _run([*argv, "--limit", "200"], server, base)
            self.assertEqual([c["text"] for c in reply["results"]],
                             [f"c{i}" for i in range(130)])
            self.assertEqual(reply["results"][0], {
                "id": "0", "author": "Asha", "when": "2026-12-01", "text": "c0"})
            self.assertNotIn("warnings", reply)
            self.assertIn("warnings", _run(argv, server, base)[1])


class TestCreateIssue(unittest.TestCase):
    ARGV = ("jira", "create-issue", "--project", "OPS", "--type", "Bug",
            "--summary", "Disk full", "--description", "on db1")
    PAYLOAD = {"fields": {"project": {"key": "OPS"}, "issuetype": {"name": "Bug"},
                          "summary": "Disk full", "description": "on db1"}}

    def test_create(self):
        server = Server({("POST", "/rest/api/2/issue"): {"id": "9", "key": "OPS-9"}})
        code, reply, _ = _run(self.ARGV, server)
        self.assertEqual((code, reply["key"]), (0, "OPS-9"))
        self.assertEqual(server.writes()[0][2], self.PAYLOAD)
        server = Server({})
        self.assertEqual(_run([*self.ARGV, "--dry-run"], server)[1]["would_send"],
                         self.PAYLOAD)
        self.assertEqual(server.sent, [])

    def test_no_description_and_empty_summary(self):
        server = Server({("POST", "/rest/api/2/issue"): {"id": "9", "key": "OPS-9"}})
        _run(self.ARGV[:8], server)
        self.assertNotIn("description", server.writes()[0][2]["fields"])
        self.assertEqual(_run([*self.ARGV[:7], " "], Server({}))[0], 2)

    def test_reply_without_an_id_is_not_a_success(self):
        self.assertEqual(_run(self.ARGV, Server({("POST", "/issue"): {}}))[0], 1)

    def test_jira_says_which_field_is_wrong(self):
        self.assertEqual(_extract_message(json.dumps(
            {"errorMessages": [], "errors": {"priority": "Priority is required",
                                             "x": {"odd": 1}}})),
            "priority: Priority is required")
        self.assertEqual(_extract_message(json.dumps(
            {"errorMessages": ["No"], "errors": {"a": "b"}})), "No; a: b")


class TestTransition(unittest.TestCase):
    MOVES = {"transitions": [
        {"id": "11", "name": "Start work", "to": {"name": "In Progress"}},
        {"id": "31", "name": "Finish", "to": {"name": "Done"}},
        {"id": "41", "name": "Reject", "to": {"name": "Closed"}},
        {"id": "51", "name": "Archive", "to": {"name": "Closed"}}]}

    def _server(self, after="Done"):
        return Server({
            ("GET", "/issue/OPS-1/transitions"): self.MOVES,
            ("POST", "/issue/OPS-1/transitions"): {},
            ("GET", "/issue/OPS-1"): {"key": "OPS-1",
                                      "fields": {"status": {"name": after}}}})

    def _move(self, to, *extra, **kw):
        server = self._server(**kw)
        return (*_run(["jira", "transition", "--key", "OPS-1", "--to", to, *extra],
                      server), server)

    def test_list(self):
        _, reply, _ = _run(["jira", "transitions", "--key", "OPS-1"], self._server())
        self.assertEqual(reply["transitions"][0],
                         {"id": "11", "name": "Start work", "to": "In Progress"})

    def test_by_status_name_or_id(self):
        for to in ("Done", "done", "Finish", "31"):
            with self.subTest(to=to):
                code, reply, _, server = self._move(to)
                self.assertEqual(code, 0)
                self.assertEqual(reply, {"key": "OPS-1", "transition": "Finish",
                                         "status": "Done"})
                self.assertEqual([w[2] for w in server.writes()],
                                 [{"transition": {"id": "31"}}])

    def test_a_transition_named_like_its_status_wins(self):
        server = self._server()
        server.replies[("GET", "/issue/OPS-1/transitions")] = {"transitions": [
            {"id": "31", "name": "Finish", "to": {"name": "Done"}},
            {"id": "32", "name": "Done", "to": {"name": "Done"}}]}
        _run(["jira", "transition", "--key", "OPS-1", "--to", "done"], server)
        self.assertEqual(server.writes()[0][2], {"transition": {"id": "32"}})

    def test_unknown_or_ambiguous_name_moves_nothing(self):
        for to, says in (("Dne", "In Progress"), ("Closed", "51"), ("", "Finish")):
            with self.subTest(to=to):
                code, _, error, server = self._move(to)
                self.assertEqual((code, server.writes()), (2, []))
                self.assertIn(says, error)

    def test_result_is_read_back(self):
        # Jira answers 204 with no body, so only a read shows what happened.
        code, reply, _, _ = self._move("Done", after="In Review")
        self.assertEqual((code, reply["status"]), (0, "In Review"))
        self.assertIn("Done", reply["warnings"][0])

    def test_failed_read_back_does_not_look_like_a_failed_move(self):
        server = self._server()
        server.replies[("GET", "/issue/OPS-1")] = ApiError(0, "network error")
        code, reply, _ = _run(["jira", "transition", "--key", "OPS-1", "--to", "Done"],
                              server)
        self.assertEqual((code, reply["status"]), (0, None))
        self.assertIn("network error", reply["warnings"][0])

    def test_dry_run(self):
        code, reply, _, server = self._move("Done", "--dry-run")
        self.assertEqual((reply["would_send"], reply["to"], server.writes()),
                         ({"transition": {"id": "31"}}, "Done", []))


if __name__ == "__main__":
    unittest.main()
