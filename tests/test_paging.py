"""A list is complete up to --limit, and says so when there is more."""
import contextlib
import io
import json
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from bailey import __main__ as cli
from bailey._http import ApiError
from bailey._paging import collect, next_token

CLOUD = "https://acme.atlassian.net"
DATA_CENTER = "https://wiki.example.com"


class FakeLists:
    """Serves `total` items, at most `cap` at a time, the way each API pages."""

    def __init__(self, total, cap=50):
        self.total, self.cap, self.calls = total, cap, []

    def __call__(self, method, url, *, params=None, json_body=None, **_):
        given = {**(params or {}), **(json_body or {})}
        self.calls.append(given)
        cloud, path = url.startswith(CLOUD), urlsplit(url).path
        size = min(int(given.get("limit") or given.get("maxResults")), self.cap)
        if path.endswith("/search/jql"):
            start = int(given.get("nextPageToken", "t0")[1:])
        elif "/api/v2/" in path or cloud and "/wiki/" in path:
            assert "start" not in given, "Cloud pages by cursor only"
            start = int(given.get("cursor", "c0")[1:])
        else:
            start = int(given.get("start") or given.get("startAt") or 0)
        end = min(start + size, self.total)
        items = [{"id": str(i), "key": f"K{i}"} for i in range(start, end)]
        more = end < self.total
        if path.endswith("/search/jql"):
            return {"issues": items, "isLast": not more,
                    **({"nextPageToken": f"t{end}"} if more else {})}
        if "/rest/api/2/" in path:
            return {"issues": items, "startAt": start, "maxResults": size,
                    "total": self.total}
        after = f"cursor=c{end}" if cloud else f"start={end}"
        return {"results": items, "size": len(items),
                "_links": {"next": f"/x?limit={size}&{after}"} if more else {}}


COMMANDS = {("confluence", "search", "--cql", "type = page"): "results",
            ("confluence", "spaces"): "results",
            ("jira", "search", "--jql", "project = OPS"): "issues"}


def _run(argv, server, base):
    env = {f"BAILEY_{p}_{k}": v for p in ("CONFLUENCE", "JIRA")
           for k, v in (("URL", base), ("TOKEN", "TOKEN-1"))}
    out = io.StringIO()
    with patch.dict("os.environ", env, clear=True), \
            patch("bailey._http.request", server), contextlib.redirect_stdout(out):
        cli.main(list(argv))
    return json.loads(out.getvalue())


class TestLists(unittest.TestCase):
    def _each(self):
        for base in (CLOUD, DATA_CENTER):
            for argv, key in COMMANDS.items():
                with self.subTest(command=argv[:2], base=base):
                    yield base, argv, key

    def test_a_long_list_is_followed_to_the_limit(self):
        for base, argv, key in self._each():
            server = FakeLists(500)
            reply = _run([*argv, "--limit", "120"], server, base)
            self.assertEqual([int(c.get("limit") or c["maxResults"])
                              for c in server.calls], [100, 70, 20])
            # The fields describe the whole list, not its last page.
            for field in {"start", "startAt"} & set(reply):
                self.assertEqual(reply[field], 0)
            for field in {"size", "limit", "maxResults"} & set(reply):
                self.assertEqual(reply[field], 120)
            self.assertEqual([i["key"] for i in reply[key]],
                             [f"K{i}" for i in range(120)])
            (warning,) = reply["warnings"]
            self.assertIn("120", warning)
            self.assertIn("--limit", warning)

    def test_a_complete_list_has_no_warning(self):
        for total in (0, 7, 25, 120):
            for base, argv, key in self._each():
                reply = _run([*argv, "--limit", "120"], FakeLists(total), base)
                self.assertEqual(len(reply[key]), total)
                self.assertNotIn("warnings", reply)

    def test_default_is_25_in_one_request(self):
        for base, argv, key in self._each():
            server = FakeLists(26)
            reply = _run(argv, server, base)
            self.assertEqual((len(reply[key]), len(server.calls)), (25, 1))
            self.assertIn("warnings", reply)

    def test_limit_must_be_positive(self):
        for value in ("0", "-5", "x"):
            for argv in COMMANDS:
                with self.subTest(value=value), \
                        contextlib.redirect_stderr(io.StringIO()), \
                        self.assertRaises(SystemExit) as ctx:
                    _run([*argv, "--limit", value], FakeLists(1), CLOUD)
                self.assertEqual(ctx.exception.code, 2)


class TestCollect(unittest.TestCase):
    def test_a_server_that_never_ends_the_list(self):
        # Always the same position, or always an empty page.
        for items, position in (([{}], lambda calls: "same"),
                                ([], lambda calls: f"new {len(calls)}")):
            calls = []

            def fetch(size, at, items=items, calls=calls):
                calls.append(at)
                if len(calls) > 9:
                    raise AssertionError("does not stop")
                return {"results": list(items)}
            reply = collect(fetch, 1000, "results",
                            lambda reply, count, p=position, c=calls: p(c))
            self.assertLessEqual(len(calls), 2)
            self.assertIn("warnings", reply)

    def test_slow_pages_have_one_deadline_together(self):
        # Each page is in time by itself; together they would take hours.
        clock = [0.0]

        def slow(server):
            def request(*args, **kw):
                clock[0] += 200
                return server(*args, **kw)
            return request

        def comments(method, url, **_):
            cid = str(int(clock[0]))
            return {"results": [{"id": cid, "body": {"storage": {"value": "x"}}}]}
        for argv, server in ((["jira", "search", "--jql", "x"], FakeLists(500, cap=1)),
                             (["confluence", "comments", "--id", "1"], comments)):
            clock[0], err = 0.0, io.StringIO()
            with self.subTest(command=argv[:2]), \
                    patch("bailey._paging.time.monotonic", lambda: clock[0]), \
                    contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
                _run(argv, slow(server), CLOUD)
            self.assertIn("--limit", json.loads(err.getvalue())["error"])
            self.assertLessEqual(clock[0], 400)

    def test_a_server_that_ignores_the_page_size(self):
        reply = collect(lambda size, at: {"results": [{}] * 10}, 3, "results",
                        lambda reply, count: None)
        self.assertEqual(len(reply["results"]), 3)
        self.assertIn("--limit", reply["warnings"][0])

    def test_jira_says_it_is_the_last_page(self):
        self.assertIsNone(next_token({"isLast": True, "nextPageToken": "x"}, 1))

    def test_not_a_list_is_an_error_and_not_an_empty_list(self):
        for reply in ({}, [], {"results": None}, {"results": {}}):
            with self.subTest(reply=reply), self.assertRaises(ApiError):
                collect(lambda size, position, r=reply: r, 5, "results",
                        lambda reply, count: None)


class TestNextLink(unittest.TestCase):
    def test_cursor_is_decoded(self):
        # The cursor is base64: sent back still encoded, it would be refused.
        link = "/wiki/rest/api/content/search?limit=1&start=1&cursor=_f_MQ%3D%3D_sa&cql=x"
        seen = []

        def server(method, url, *, params=None, **_):
            self.assertNotIn("start", params)
            seen.append(params.get("cursor"))
            return {"results": [{}], "_links": {"next": link} if len(seen) == 1 else {}}
        _run(["confluence", "search", "--cql", "x", "--limit", "2"], server, CLOUD)
        self.assertEqual(seen, [None, parse_qs(urlsplit(link).query)["cursor"][0]])


if __name__ == "__main__":
    unittest.main()
