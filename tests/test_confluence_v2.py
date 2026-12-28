"""Confluence Cloud uses REST v2; Data Center keeps v1.

FakeCloud follows Atlassian's v2 OpenAPI spec: it answers 410 for the removed
v1 endpoints and 400 for a write with a missing or unknown field.
"""
import contextlib
import io
import json
import unittest
from unittest.mock import patch

from bailey import __main__ as cli
from bailey._http import (ApiError, AuthError, BridgeError, ConflictError,
                          NotFoundError, UsageError, _extract_message)
from bailey.confluence import Confluence

SITE = "https://acme.atlassian.net"
GATEWAY = ("https://api.atlassian.com/ex/confluence/"
           "1a11d016-8984-4c3e-b9ab-142dd06acb1b/wiki")
OPS = {"id": "77", "key": "OPS", "name": "Operations", "type": "global",
       "status": "current", "currentActiveAlias": "OPS"}
CREATE = {"required": {"spaceId"},
          "allowed": {"spaceId", "status", "title", "parentId", "body", "subtype"}}
UPDATE = {"required": {"id", "status", "title", "body", "version"},
          "allowed": {"id", "status", "title", "spaceId", "parentId", "ownerId",
                      "body", "version"}}


def _page(pid="1", **over):
    return {"id": pid, "status": "current", "title": "Runbook", "spaceId": "77",
            "version": {"number": 7, "message": "", "minorEdit": False,
                        "authorId": "acc-1", "createdAt": "2026-01-02T03:04:05.000Z"},
            "body": {"storage": {"representation": "storage", "value": "<p>old</p>"}},
            "_links": {"webui": "/spaces/OPS/pages/1", "base": SITE + "/wiki"}, **over}


class FakeCloud:
    def __init__(self, base=SITE + "/wiki"):
        self.base = base
        self.pages = {"1": _page()}
        self.blogs = {"9": _page("9", title="News")}
        self.spaces = [OPS]
        self.fail = {}          # path prefix -> exception
        self.calls = []

    def writes(self):
        return [c for c in self.calls if c[0] != "GET"]

    def __call__(self, method, url, *, params=None, json_body=None, **_):
        assert url.startswith(self.base), url
        path = url[len(self.base):]
        self.calls.append((method, path, params, json_body))
        for prefix, error in self.fail.items():
            if path.startswith(prefix):
                raise error
        if path == "/rest/api/content/search":
            return {"results": [{"id": "1", "type": "page"}]}
        if not path.startswith("/api/v2/"):
            raise ApiError(410, "This deprecated endpoint has been removed.")
        kind, _, rest = path[len("/api/v2/"):].partition("/")
        if kind == "spaces":
            if rest:
                return next(dict(s) for s in self.spaces if s["id"] == rest)
            found = self.spaces
            if params and "keys" in params:      # case-insensitive, comma-separated
                keys = params["keys"].lower().split(",")
                found = [s for s in found if s["key"].lower() in keys]
            return {"results": [dict(s) for s in found], "_links": {"base": self.base}}
        store = self.pages if kind == "pages" else self.blogs
        if method == "POST":
            self._check(CREATE, json_body)
            return _page("2", title=json_body["title"], version={"number": 1})
        if rest not in store:
            raise NotFoundError("HTTP 404: Cannot find a page")
        if method == "PUT":
            self._check(UPDATE, json_body)
            assert set(json_body["version"]) <= {"number", "message"}, json_body
            return {**store[rest], "version": {"number": json_body["version"]["number"]}}
        page = json.loads(json.dumps(store[rest]))
        if (params or {}).get("body-format") != "storage":
            page["body"] = {}
        return page

    @staticmethod
    def _check(schema, body):
        if not schema["required"] <= set(body) <= schema["allowed"]:
            raise ApiError(400, f"bad fields {sorted(body)}")
        assert body["body"].get("representation") == "storage", body


class V2Case(unittest.TestCase):
    base = SITE + "/wiki"

    def setUp(self):
        self.cloud = FakeCloud(self.base)
        patcher = patch("bailey._http.request", self.cloud)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = Confluence(self.base, bearer="t")


class TestReads(V2Case):
    def test_get_page_keeps_the_v1_fields_agents_use(self):
        page = self.client.get_page("1")
        self.assertEqual((page["id"], page["type"], page["status"], page["title"]),
                         ("1", "page", "current", "Runbook"))
        self.assertEqual(page["body"]["storage"]["value"], "<p>old</p>")
        self.assertEqual({k: page["space"][k] for k in ("id", "key", "name")},
                         {"id": 77, "key": "OPS", "name": "Operations"})
        version = page["version"]
        self.assertEqual((version["number"], version["when"], version["by"]),
                         (7, "2026-01-02T03:04:05.000Z", {"accountId": "acc-1"}))
        self.assertNotIn("warnings", page)

    def test_get_page_without_the_space_scope_still_returns_the_page(self):
        for error in (AuthError("HTTP 403: scope"), NotFoundError("HTTP 404: x")):
            with self.subTest(error=error):
                self.cloud.fail = {"/api/v2/spaces": error}
                page = self.client.get_page("1")
                self.assertEqual(page["space"], {"id": 77})
                self.assertIn("read:space:confluence", page["warnings"][0])

    def test_page_text_needs_only_one_request(self):
        self.assertEqual(self.client.page_text("1"), {
            "id": "1", "title": "Runbook", "status": "current", "version": 7, "text": "old"})
        self.assertEqual(len(self.cloud.calls), 1)

    def test_get_page_falls_back_to_a_blog_post(self):
        page = self.client.get_page("9")
        self.assertEqual((page["type"], page["title"]), ("blogpost", "News"))
        self.assertEqual(self.client.page_text("9")["title"], "News")

    def test_an_id_that_is_neither_is_not_found(self):
        with self.assertRaises(NotFoundError):
            self.client.get_page("404")

    def test_a_failed_blog_lookup_is_not_reported_as_not_found(self):
        self.cloud.fail = {"/api/v2/blogposts": ApiError(0, "network error")}
        with self.assertRaises(ApiError):
            self.client.get_page("9")

    def test_trashed_and_draft_pages_are_not_found_as_in_v1(self):
        # v2 returns them; v1 answered 404.
        for status in ("trashed", "deleted", "draft"):
            with self.subTest(status=status):
                self.cloud.pages["1"]["status"] = status
                with self.assertRaisesRegex(NotFoundError, status):
                    self.client.get_page("1")

    def test_hostile_space_id_never_reaches_a_url(self):
        self.cloud.pages["1"]["spaceId"] = "77/../../x"
        with self.assertRaises(ApiError):
            self.client.get_page("1")
        self.assertEqual(len(self.cloud.calls), 1)

    def test_spaces_keep_the_v1_envelope(self):
        result = self.client.spaces()
        self.assertEqual((result["start"], result["limit"], result["size"]), (0, 25, 1))
        self.assertEqual((result["results"][0]["id"], result["results"][0]["key"]),
                         (77, "OPS"))

    def test_search_stays_on_v1(self):
        self.client.search("type = page")
        self.assertEqual(self.cloud.calls[0][1], "/rest/api/content/search")


class TestCreate(V2Case):
    def test_resolves_the_space_key_and_posts(self):
        result = self.client.create_page("ops", "T", "<p>x</p>", parent_id="42")
        method, path, _, body = self.cloud.calls[-1]
        self.assertEqual((method, path), ("POST", "/api/v2/pages"))
        self.assertEqual(body, {
            "spaceId": "77", "status": "current", "title": "T", "parentId": "42",
            "body": {"representation": "storage", "value": "<p>x</p>"}})
        self.assertEqual((result["id"], result["type"], result["space"]["key"],
                          result["version"]["number"]), ("2", "page", "OPS", 1))

    def test_dry_run_shows_exactly_what_is_sent(self):
        preview = self.client.create_page("OPS", "T", "<p>x</p>", dry_run=True)
        self.assertEqual(self.cloud.writes(), [])
        self.client.create_page("OPS", "T", "<p>x</p>")
        self.assertEqual(preview, {"dry_run": True,
                                   "would_send": self.cloud.writes()[0][3]})

    def test_unknown_space_is_not_found_and_nothing_is_written(self):
        with self.assertRaisesRegex(NotFoundError, "NOPE"):
            self.client.create_page("NOPE", "T", "x")
        self.assertEqual(self.cloud.writes(), [])

    def test_a_key_that_names_several_spaces_is_refused_before_any_request(self):
        for key in ("OPS,HR", "", " "):
            with self.subTest(key=key), self.assertRaises(UsageError):
                self.client.create_page(key, "T", "x")
        self.assertEqual(self.cloud.calls, [])

    def test_never_writes_to_a_space_that_was_not_asked_for(self):
        with patch.object(self.cloud, "spaces", [dict(OPS, key="HR", id="5")]), \
                patch("bailey._http.request", side_effect=lambda m, u, **k: (
                    {"results": self.cloud.spaces} if m == "GET" else self.fail("wrote"))):
            with self.assertRaises(NotFoundError):
                self.client.create_page("LEGAL", "T", "x")

    def test_a_key_wins_over_another_spaces_alias(self):
        self.cloud.spaces = [dict(OPS, id="5", key="OLD", currentActiveAlias="OPS"), OPS]
        with patch.object(self.client, "_req_v2", return_value={
                "results": self.cloud.spaces}):
            preview = self.client.create_page("OPS", "T", "x", dry_run=True)
        self.assertEqual(preview["would_send"]["spaceId"], "77")

    def test_a_reply_without_an_id_is_an_error(self):
        with patch("bailey._http.request", side_effect=lambda m, u, **k: (
                {"results": [OPS]} if m == "GET" else {})):
            with self.assertRaises(ApiError):
                self.client.create_page("OPS", "T", "x")


class TestUpdate(V2Case):
    def test_sends_what_the_v2_schema_requires(self):
        result = self.client.update_page("1", storage_body="<p>new</p>",
                                         expect_version=7, message="why")
        self.assertEqual(self.cloud.writes(), [("PUT", "/api/v2/pages/1", None, {
            "id": "1", "status": "current", "title": "Runbook",
            "version": {"number": 8, "message": "why"},
            "body": {"representation": "storage", "value": "<p>new</p>"}})])
        self.assertEqual((result["id"], result["type"], result["version"]["number"]),
                         ("1", "page", 8))
        self.assertNotIn("warnings", result)

    def test_title_only_update_keeps_the_body(self):
        self.client.update_page("1", title="New")
        body = self.cloud.writes()[0][3]
        self.assertEqual((body["title"], body["body"]["value"]), ("New", "<p>old</p>"))

    def test_title_only_update_never_blanks_a_page_whose_body_is_missing(self):
        self.cloud.pages["1"]["body"] = {}
        with self.assertRaises(ApiError):
            self.client.update_page("1", title="New")
        self.assertEqual(self.cloud.writes(), [])

    def test_version_mismatch_writes_nothing(self):
        with self.assertRaises(ConflictError):
            self.client.update_page("1", storage_body="x", expect_version=6)
        self.assertEqual(self.cloud.writes(), [])

    def test_only_a_current_page_is_updated(self):
        # v2 would restore a trashed page and drop the new body.
        for status in ("trashed", "deleted", "draft", "archived", None):
            with self.subTest(status=status):
                self.cloud.pages["1"]["status"] = status
                with self.assertRaises(BridgeError):
                    self.client.update_page("1", storage_body="x")
        self.assertEqual(self.cloud.writes(), [])

    def test_a_blog_post_is_not_updated(self):
        with self.assertRaises(NotFoundError):
            self.client.update_page("9", storage_body="x")
        self.assertEqual(self.cloud.writes(), [])

    def test_minor_saves_and_warns_in_the_json_only(self):
        env = {"BAILEY_CONFLUENCE_URL": SITE, "BAILEY_CONFLUENCE_TOKEN": "t"}
        for extra, writes in ((["--dry-run"], 0), ([], 1)):
            with self.subTest(extra=extra):
                out, err = io.StringIO(), io.StringIO()
                with patch.dict("os.environ", env, clear=True), \
                        patch("sys.stdin", io.TextIOWrapper(io.BytesIO(b"<p>n</p>"))), \
                        contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    cli.main(["confluence", "update-page", "--id", "1", "--file", "-",
                              "--minor", *extra])
                self.assertIn("minor", json.loads(out.getvalue())["warnings"][0])
                self.assertEqual(err.getvalue(), "")
                self.assertEqual(len(self.cloud.writes()), writes)


class TestMalformedReplies(unittest.TestCase):
    """A 2xx that is not what the API promises is an error, never exit 0."""

    def _client(self, get, put=None):
        patcher = patch("bailey._http.request",
                        side_effect=lambda m, u, **k: get if m == "GET" else put)
        patcher.start()
        self.addCleanup(patcher.stop)
        return Confluence(SITE, bearer="t")

    def test_reads(self):
        for reply in ({}, [], {"results": None}, {"results": ["x"]}):
            with self.subTest(reply=reply):
                c = self._client(reply)
                for call in (lambda: c.get_page("1"), lambda: c.page_text("1"),
                             c.spaces, lambda: c.create_page("OPS", "T", "x"),
                             lambda: c.update_page("1", storage_body="x")):
                    with self.assertRaises(ApiError):
                        call()

    def test_a_saved_write_is_never_reported_as_failed(self):
        # An agent that sees a failure retries, and writes twice.
        for space_id in (None, "x", ""):
            with self.subTest(space_id=space_id):
                c = self._client(_page(), _page(spaceId=space_id))
                self.assertEqual(c.update_page("1", storage_body="x")["id"], "1")

    def test_a_page_without_a_space_id_is_still_readable(self):
        self.assertEqual(self._client(_page(spaceId=None)).get_page("1")["id"], "1")

    def test_update_reply_without_an_id(self):
        with self.assertRaises(ApiError):
            self._client(_page(), {}).update_page("1", storage_body="x")


class TestGateway(V2Case):
    base = GATEWAY

    def test_service_accounts_use_v2_through_the_gateway(self):
        self.client.get_page("1")
        self.client.create_page("OPS", "T", "x")
        self.client.update_page("1", storage_body="x")
        self.client.spaces()


class TestDataCenterStaysOnV1(unittest.TestCase):
    def test_every_command_uses_v1(self):
        urls = []

        def server(method, url, **kw):
            urls.append(url)
            return {"id": "1", "title": "T", "version": {"number": 1}, "results": [],
                    "body": {"storage": {"value": "x"}}}
        with patch("bailey._http.request", server):
            c = Confluence("https://wiki.example.com", bearer="t")
            c.get_page("1")
            c.spaces()
            c.search("type = page")
            c.comments("1")
            c.add_comment("1", "hi")
            c.create_page("OPS", "T", "x")
            result = c.update_page("1", storage_body="x", minor_edit=True)
        self.assertNotIn("warnings", result)
        for url in urls:
            self.assertTrue(url.startswith("https://wiki.example.com/rest/api/"), url)


    def test_title_only_update_never_blanks_a_page_whose_body_is_missing(self):
        with patch("bailey._http.request", side_effect=lambda m, u, **k: (
                {"id": "1", "title": "T", "version": {"number": 1}} if m == "GET"
                else self.fail("wrote"))):
            with self.assertRaises(ApiError):
                Confluence("https://wiki.example.com", bearer="t").update_page(
                    "1", title="New")


class TestV2ErrorMessage(unittest.TestCase):
    def test_title_and_detail_are_shown(self):
        # Body seen on a live Cloud site, 2026-12-27.
        self.assertEqual(_extract_message(json.dumps({"errors": [
            {"status": 404, "code": "NOT_FOUND",
             "title": "Cannot find a page with id [9]", "detail": None}]})),
            "Cannot find a page with id [9]")

    def test_other_shapes_of_errors_are_safe(self):
        for body in ('{"errors": {"summary": 1}}', '{"errors": [1, null]}',
                     '{"errors": []}', '{"errors": [{"title": 5}]}'):
            self.assertEqual(_extract_message(body), "")


if __name__ == "__main__":
    unittest.main()
