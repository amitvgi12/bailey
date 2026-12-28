"""Regression tests for the 2026-12-10 security audit findings.

Run: python -m unittest discover tests -v

The redirect and response-size tests use throwaway HTTP servers on
127.0.0.1 (loopback only, nothing leaves the machine).
"""
import http.server
import io
import threading
import time
import unittest
import urllib.request
from unittest.mock import patch

from bailey import _http
from bailey._http import ApiError, UsageError
from bailey.confluence import Confluence
from bailey.jira import Jira


# --------------------------------------------------------------- test servers
class _Server:
    """A loopback HTTP server whose handler is built per test."""

    def __init__(self, handler_cls):
        self.requests = []  # (method, path, authorization header)
        outer = self

        class Handler(handler_cls):
            def log_message(self, *args):  # keep test output quiet
                pass

            def _record(self):
                outer.requests.append(
                    (self.command, self.path, self.headers.get("Authorization")))

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


def _json_ok_handler(body=b'{"id": "1"}'):
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self._record()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        do_POST = do_PUT = do_GET
    return H


def _redirect_handler(location):
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self._record()
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()
        do_POST = do_PUT = do_GET
    return H


# ------------------------------------------------- finding 1: redirect leaks
class TestRedirectsKeepCredentialsOnOrigin(unittest.TestCase):
    def test_cross_origin_redirect_is_refused_and_token_not_sent(self):
        with _Server(_json_ok_handler()) as other:
            with _Server(_redirect_handler(other.url + "/steal")) as origin:
                with self.assertRaises(ApiError) as ctx:
                    _http.request("GET", origin.url + "/rest/api/space",
                                  bearer="secret-pat", max_retries=0)
            self.assertEqual(other.requests, [],
                             "the other host must receive no request at all")
        self.assertIn("redirect", str(ctx.exception).lower())
        self.assertNotIn("secret-pat", str(ctx.exception))

    def test_same_origin_redirect_on_get_is_followed(self):
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self._record()
                if self.path == "/old":
                    self.send_response(301)
                    self.send_header("Location", "/new")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with _Server(H) as srv:
            result = _http.request("GET", srv.url + "/old", bearer="t",
                                   max_retries=0)
        self.assertEqual(result, {"ok": True})
        self.assertEqual([r[1] for r in srv.requests], ["/old", "/new"])

    def test_redirect_on_write_is_refused(self):
        # A redirected POST becomes a GET in urllib: the write never happens.
        with _Server(_redirect_handler("/elsewhere")) as srv:
            with self.assertRaises(ApiError):
                _http.request("POST", srv.url + "/rest/api/content",
                              bearer="t", json_body={"x": 1}, max_retries=0)
            self.assertEqual([r[0] for r in srv.requests], ["POST"])

    def test_handler_refuses_scheme_downgrade(self):
        handler = _http._SameOriginRedirectHandler()
        req = urllib.request.Request("https://wiki.example.com/rest/api/space",
                                     headers={"Authorization": "Bearer t"})
        with self.assertRaises(ApiError):
            handler.redirect_request(req, None, 302, "Found", {},
                                     "http://wiki.example.com/rest/api/space")

    def test_handler_treats_default_port_as_same_origin(self):
        handler = _http._SameOriginRedirectHandler()
        req = urllib.request.Request("https://wiki.example.com/a")
        new = handler.redirect_request(req, None, 301, "Moved", {},
                                       "https://wiki.example.com:443/b")
        self.assertIsNotNone(new)


# --------------------------------------- finding 2: false success on writes
class TestNonJsonSuccessIsAnError(unittest.TestCase):
    def test_html_200_is_an_api_error(self):
        page = b"<html><body>Sign in with SSO</body></html>"

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)

            def log_message(self, *a):
                pass

        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        try:
            with self.assertRaises(ApiError) as ctx:
                _http.request("GET", "http://127.0.0.1:%d/x"
                              % httpd.server_address[1], max_retries=0)
        finally:
            httpd.shutdown()
            httpd.server_close()
        self.assertNotIn("Sign in", str(ctx.exception))  # no body echoed

    @patch("bailey.confluence._http.request")
    def test_create_page_without_id_is_an_error(self, mock_req):
        mock_req.return_value = {}
        c = Confluence("https://wiki.example.com", bearer="t")
        with self.assertRaises(ApiError):
            c.create_page("OPS", "T", "<p>x</p>")

    @patch("bailey.confluence._http.request")
    def test_update_page_without_id_is_an_error(self, mock_req):
        live = {"id": "123", "title": "T", "version": {"number": 7},
                "body": {"storage": {"value": "<p>old</p>"}}}
        mock_req.side_effect = lambda method, url, **kw: (
            live if method == "GET" else {})
        c = Confluence("https://wiki.example.com", bearer="t")
        with self.assertRaises(ApiError):
            c.update_page("123", storage_body="<p>new</p>", expect_version=7)

    @patch("bailey.jira._http.request")
    def test_comment_without_id_is_an_error(self, mock_req):
        mock_req.return_value = {}
        j = Jira("https://acme.atlassian.net", bearer="t")
        with self.assertRaises(ApiError):
            j.add_comment("OPS-1", "hello")

    @patch("bailey.jira._http.request")
    def test_comment_with_id_passes_through(self, mock_req):
        mock_req.return_value = {"id": "10001", "body": "hello"}
        j = Jira("https://acme.atlassian.net", bearer="t")
        self.assertEqual(j.add_comment("OPS-1", "hello")["id"], "10001")


# ------------------------------- finding 3: unbounded size and duration
class TestResponseLimits(unittest.TestCase):
    def test_oversized_body_is_refused(self):
        body = b'{"pad": "' + b"a" * 2048 + b'"}'
        with _Server(_json_ok_handler(body)) as srv, \
                patch.object(_http, "MAX_RESPONSE_BYTES", 1024):
            with self.assertRaises(ApiError) as ctx:
                _http.request("GET", srv.url + "/big", max_retries=0)
        self.assertIn("too large", str(ctx.exception))

    def test_slow_drip_body_hits_the_overall_deadline(self):
        class Drip(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "1000")
                self.end_headers()
                try:
                    for _ in range(1000):  # one byte every 0.1 s
                        self.wfile.write(b" ")
                        self.wfile.flush()
                        time.sleep(0.1)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *a):
                pass

        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Drip)
        threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        start = time.monotonic()
        try:
            with self.assertRaises(ApiError) as ctx:
                _http.request("GET", "http://127.0.0.1:%d/drip"
                              % httpd.server_address[1],
                              timeout=5, deadline=1.0, max_retries=0)
        finally:
            httpd.shutdown()
            httpd.server_close()
        self.assertLess(time.monotonic() - start, 4.0)
        self.assertIn("deadline", str(ctx.exception))

    def test_retry_sleep_never_passes_the_deadline(self):
        err = _http.urllib.error.HTTPError(
            "http://x", 503, "busy", {"Retry-After": "60"}, io.BytesIO(b""))
        with patch.object(_http, "_open", side_effect=err), \
                patch.object(_http.time, "sleep") as sleep:
            with self.assertRaises(ApiError):
                _http.request("GET", "http://x", deadline=10, max_retries=3)
        sleep.assert_not_called()

    def test_network_error_on_a_write_is_not_retried(self):
        # The server may have applied the POST before the connection broke;
        # a blind retry could create a duplicate page or comment.
        with patch.object(_http, "_open", side_effect=TimeoutError()) as op, \
                patch.object(_http.time, "sleep"):
            with self.assertRaises(ApiError) as ctx:
                _http.request("POST", "http://x", json_body={}, max_retries=3)
        self.assertEqual(op.call_count, 1)
        self.assertIn("may or may not", str(ctx.exception))

    def test_network_error_on_a_read_is_retried(self):
        with patch.object(_http, "_open", side_effect=TimeoutError()) as op, \
                patch.object(_http.time, "sleep"):
            with self.assertRaises(ApiError):
                _http.request("GET", "http://x", max_retries=2)
        self.assertEqual(op.call_count, 3)


# --------------------------- remaining findings: retries and Retry-After
class TestRetryPolicy(unittest.TestCase):
    def _http_error(self, code, retry_after=None):
        """A side effect that raises a fresh HTTPError per attempt, as urllib does."""
        hdrs = {"Retry-After": retry_after} if retry_after else {}

        def raise_it(*args, **kwargs):
            raise _http.urllib.error.HTTPError("http://x", code, "err", hdrs,
                                               io.BytesIO(b""))
        return raise_it

    def test_gateway_errors_on_a_write_are_not_retried(self):
        # A 502/504 can arrive after the server applied the write.
        for code in (502, 504):
            with patch.object(_http, "_open", side_effect=self._http_error(code)) as op, \
                    patch.object(_http.time, "sleep"):
                with self.assertRaises(ApiError, msg=code):
                    _http.request("POST", "http://x", json_body={}, max_retries=3)
            self.assertEqual(op.call_count, 1, code)

    def test_explicit_backpressure_on_a_write_is_retried(self):
        # 429 and 503 mean the server did not take the request.
        for code in (429, 503):
            with patch.object(_http, "_open", side_effect=self._http_error(code)) as op, \
                    patch.object(_http.time, "sleep"):
                with self.assertRaises(ApiError, msg=code):
                    _http.request("PUT", "http://x", json_body={}, max_retries=2)
            self.assertEqual(op.call_count, 3, code)

    def test_gateway_errors_on_a_read_are_retried(self):
        with patch.object(_http, "_open", side_effect=self._http_error(504)) as op, \
                patch.object(_http.time, "sleep"):
            with self.assertRaises(ApiError):
                _http.request("GET", "http://x", max_retries=2)
        self.assertEqual(op.call_count, 3)

    def test_hostile_retry_after_values_fall_back_to_backoff(self):
        for value in ("nan", "-5", "inf", "-inf", "1e400", "Wed, 21 Oct 2026 07:28:00 GMT"):
            delay = _http._retry_delay(value, 1)
            self.assertTrue(0 <= delay <= 60, (value, delay))
        self.assertEqual(_http._retry_delay("7", 0), 7.0)
        self.assertEqual(_http._retry_delay("600", 0), 60.0)


# ------------------------------------------- release pipeline hardening
class TestWorkflowPinning(unittest.TestCase):
    def _workflows(self):
        import pathlib
        root = pathlib.Path(__file__).resolve().parent.parent / ".github" / "workflows"
        return {p.name: p.read_text(encoding="utf-8") for p in sorted(root.glob("*.yml"))}

    def test_every_action_is_pinned_to_a_commit_sha(self):
        import re
        for name, text in self._workflows().items():
            for ref in re.findall(r"uses:\s*(\S+)", text):
                self.assertRegex(ref, r"@[0-9a-f]{40}$", f"{name}: {ref}")

    def test_workflows_default_to_read_only_token(self):
        for name, text in self._workflows().items():
            self.assertRegex(text, r"(?m)^permissions:\s*\n\s+contents: read", name)

    def test_build_tools_are_installed_from_hashes(self):
        text = self._workflows()["publish.yml"]
        self.assertIn("--require-hashes", text)
        self.assertNotRegex(text, r"pip install --upgrade build")


# ------------------------------- finding 4: ids and keys in URL paths
class TestIdentifierValidation(unittest.TestCase):
    @patch("bailey.confluence._http.request")
    def test_page_id_must_be_numeric(self, mock_req):
        c = Confluence("https://acme.atlassian.net", bearer="t")
        for bad in ("123/../../space", "123?expand=x", "../admin", "", "12 3"):
            with self.assertRaises(UsageError, msg=bad):
                c.get_page(bad)
        mock_req.assert_not_called()

    @patch("bailey.confluence._http.request")
    def test_update_and_parent_ids_are_checked(self, mock_req):
        c = Confluence("https://acme.atlassian.net", bearer="t")
        with self.assertRaises(UsageError):
            c.update_page("1/../2", storage_body="x")
        with self.assertRaises(UsageError):
            c.create_page("OPS", "T", "x", parent_id="1?x=y")
        mock_req.assert_not_called()

    @patch("bailey.jira._http.request")
    def test_issue_key_must_look_like_a_key_or_id(self, mock_req):
        j = Jira("https://acme.atlassian.net", bearer="t")
        for bad in ("OPS-1/../../myself", "OPS-1?x=1", "../serverInfo", "OPS", ""):
            with self.assertRaises(UsageError, msg=bad):
                j.get_issue(bad)
            with self.assertRaises(UsageError, msg=bad):
                j.add_comment(bad, "hi")
        mock_req.assert_not_called()

    @patch("bailey.jira._http.request")
    def test_valid_keys_and_ids_are_accepted(self, mock_req):
        mock_req.return_value = {"id": "1"}
        j = Jira("https://acme.atlassian.net", bearer="t")
        for good in ("OPS-42", "AB_C2-7", "ops-42", "10001"):
            j.get_issue(good)
        c = Confluence("https://acme.atlassian.net", bearer="t")
        with patch("bailey.confluence._http.request", return_value={"id": "1"}):
            c.get_page("123456")

    def test_usage_error_exit_code_is_2(self):
        self.assertEqual(UsageError.exit_code, 2)


if __name__ == "__main__":
    unittest.main()
