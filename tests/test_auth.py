"""Tests for gateway auth: service-account OAuth (client credentials) and
scoped service-account tokens through api.atlassian.com.

Run: python -m unittest discover tests -v
The token-endpoint tests use a throwaway HTTP server on 127.0.0.1.
"""
import contextlib
import http.server
import io
import json
import threading
import unittest
import urllib.parse
from unittest.mock import patch

from bailey import __main__ as cli
from bailey import _auth
from bailey._auth import ClientCredentials
from bailey._http import ApiError, AuthError
from bailey.confluence import Confluence
from bailey.jira import Jira

CLOUD = "1a11d016-8984-4c3e-b9ab-142dd06acb1b"  # example from Atlassian's docs


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class _TokenServer:
    """Loopback stand-in for auth.atlassian.com/oauth/token."""

    def __init__(self, replies):
        self.replies = list(replies)  # (status, dict) per request
        self.seen = []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                outer.seen.append({
                    "path": self.path,
                    "ctype": self.headers.get("Content-Type"),
                    "auth": self.headers.get("Authorization"),
                    "form": dict(urllib.parse.parse_qsl(
                        self.rfile.read(length).decode())),
                })
                status, body = outer.replies.pop(0)
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *a):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d/oauth/token" % self.httpd.server_address[1]

    def __enter__(self):
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


# ------------------------------------------------------------ configuration
class TestGatewayConfiguration(unittest.TestCase):
    def test_client_credentials_use_the_gateway_and_no_static_token(self):
        env = {"BAILEY_CONFLUENCE_CLOUD_ID": CLOUD,
               "BAILEY_CONFLUENCE_CLIENT_ID": "cid",
               "BAILEY_CONFLUENCE_CLIENT_SECRET": "csecret"}
        c = Confluence.from_env(env)
        self.assertEqual(
            c.api, f"https://api.atlassian.com/ex/confluence/{CLOUD}/wiki/rest/api")
        self.assertIsInstance(c._oauth, ClientCredentials)
        self.assertIsNone(c._auth["bearer"])
        self.assertIsNone(c._auth["basic"])

    def test_jira_client_credentials_gateway_url(self):
        env = {"BAILEY_JIRA_CLOUD_ID": CLOUD, "BAILEY_JIRA_CLIENT_ID": "cid",
               "BAILEY_JIRA_CLIENT_SECRET": "csecret"}
        j = Jira.from_env(env)
        self.assertEqual(j.api, f"https://api.atlassian.com/ex/jira/{CLOUD}/rest/api/2")
        self.assertIsInstance(j._oauth, ClientCredentials)

    def test_scoped_token_with_cloud_id_uses_gateway_bearer(self):
        env = {"BAILEY_CONFLUENCE_CLOUD_ID": CLOUD,
               "BAILEY_CONFLUENCE_TOKEN": "scoped"}
        c = Confluence.from_env(env)
        self.assertTrue(c.api.startswith("https://api.atlassian.com/ex/confluence/"))
        self.assertEqual(c._auth["bearer"], "scoped")
        self.assertIsNone(c._oauth)

    def test_scoped_token_with_email_uses_gateway_basic(self):
        env = {"BAILEY_JIRA_CLOUD_ID": CLOUD, "BAILEY_JIRA_TOKEN": "scoped",
               "BAILEY_JIRA_EMAIL": "bot@serviceaccount.atlassian.com"}
        j = Jira.from_env(env)
        self.assertTrue(j.api.startswith("https://api.atlassian.com/ex/jira/"))
        self.assertEqual(j._auth["basic"],
                         ("bot@serviceaccount.atlassian.com", "scoped"))

    def test_cloud_id_wins_over_site_url(self):
        env = {"BAILEY_JIRA_URL": "https://acme.atlassian.net",
               "BAILEY_JIRA_CLOUD_ID": CLOUD, "BAILEY_JIRA_TOKEN": "t"}
        self.assertTrue(Jira.from_env(env).api.startswith("https://api.atlassian.com/"))

    def test_site_url_without_cloud_id_is_unchanged(self):
        env = {"BAILEY_JIRA_URL": "https://acme.atlassian.net",
               "BAILEY_JIRA_TOKEN": "t"}
        self.assertEqual(Jira.from_env(env).api, "https://acme.atlassian.net/rest/api/2")

    def test_misconfigurations_fail_closed_with_exit_3(self):
        bad = [
            # half a client credential
            {"BAILEY_JIRA_CLOUD_ID": CLOUD, "BAILEY_JIRA_CLIENT_ID": "cid"},
            {"BAILEY_JIRA_CLOUD_ID": CLOUD, "BAILEY_JIRA_CLIENT_SECRET": "s"},
            # OAuth without the cloud id (no gateway URL to call)
            {"BAILEY_JIRA_CLIENT_ID": "cid", "BAILEY_JIRA_CLIENT_SECRET": "s",
             "BAILEY_JIRA_URL": "https://acme.atlassian.net"},
            # ambiguous: two credentials
            {"BAILEY_JIRA_CLOUD_ID": CLOUD, "BAILEY_JIRA_CLIENT_ID": "cid",
             "BAILEY_JIRA_CLIENT_SECRET": "s", "BAILEY_JIRA_TOKEN": "t"},
            # cloud id that is not a UUID (it goes into the URL path)
            {"BAILEY_JIRA_CLOUD_ID": "../../evil", "BAILEY_JIRA_TOKEN": "t"},
            {"BAILEY_JIRA_CLOUD_ID": CLOUD + "/x", "BAILEY_JIRA_TOKEN": "t"},
            # cloud id but no credential at all
            {"BAILEY_JIRA_CLOUD_ID": CLOUD},
        ]
        for env in bad:
            with self.assertRaises(AuthError, msg=env) as ctx:
                Jira.from_env(env)
            self.assertEqual(ctx.exception.exit_code, 3)
            self.assertNotIn("csecret", str(ctx.exception))

    def test_secret_is_not_in_repr(self):
        cc = ClientCredentials("cid", "csecret")
        self.assertNotIn("csecret", repr(cc))


# ------------------------------------------------- static credentials
class TestStaticCredentialSafety(unittest.TestCase):
    """README: bailey never echoes credentials. W1: nor sends them unencrypted."""

    def _run_cli(self, env):
        err = io.StringIO()
        with patch.dict("os.environ", env, clear=True), \
                patch("bailey._http._open", side_effect=OSError("no network")) as net, \
                patch("time.sleep"), contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit) as ctx:
            cli.main(["confluence", "spaces"])
        return ctx.exception.code, err.getvalue(), net

    def test_unusable_bearer_token_is_refused_without_echoing_it(self):
        # http.client raises ValueError quoting the whole header, token included.
        for token in ("SECRET\nPART", "SECRET\r\nX: y", "SECRET PART", "SECRET\u2019"):
            with self.subTest(token=token):
                code, err, net = self._run_cli({
                    "BAILEY_CONFLUENCE_URL": "https://wiki.example.com",
                    "BAILEY_CONFLUENCE_TOKEN": token})
                self.assertEqual(code, 3)
                self.assertEqual(json.loads(err)["exit_code"], 3)
                self.assertNotIn("SECRET", err)
                net.assert_not_called()

    def test_basic_password_may_hold_any_character(self):
        # Pre-7.9 Server uses username + password; Basic is base64-encoded.
        _, static, _ = _auth.from_env({
            "BAILEY_JIRA_URL": "https://jira.example.com",
            "BAILEY_JIRA_EMAIL": "me", "BAILEY_JIRA_TOKEN": "p\u00e4ss word"},
            "JIRA", "jira")
        self.assertEqual(static["basic"], ("me", "p\u00e4ss word"))

    def test_plain_http_to_atlassian_cloud_is_refused_before_any_request(self):
        for url in ("http://acme.atlassian.net", "HTTP://Acme.Atlassian.NET/wiki"):
            with self.subTest(url=url):
                code, err, net = self._run_cli({
                    "BAILEY_CONFLUENCE_URL": url, "BAILEY_CONFLUENCE_TOKEN": "t"})
                self.assertEqual(code, 3)
                self.assertIn("https://", err)
                net.assert_not_called()

    def test_plain_http_to_a_self_hosted_instance_still_works(self):
        base, _, _ = _auth.from_env({
            "BAILEY_JIRA_URL": "http://jira.internal", "BAILEY_JIRA_TOKEN": "t"},
            "JIRA", "jira")
        self.assertEqual(base, "http://jira.internal")


# --------------------------------------------------------- token minting
class TestClientCredentials(unittest.TestCase):
    def test_mints_with_a_form_encoded_client_credentials_request(self):
        ok = {"access_token": "AT1", "expires_in": 3600, "token_type": "Bearer"}
        with _TokenServer([(200, ok)]) as srv:
            cc = ClientCredentials("cid", "csecret", token_url=srv.url)
            self.assertEqual(cc.token(), "AT1")
        req = srv.seen[0]
        self.assertEqual(req["ctype"], "application/x-www-form-urlencoded")
        self.assertEqual(req["form"], {"grant_type": "client_credentials",
                                       "client_id": "cid",
                                       "client_secret": "csecret"})
        self.assertIsNone(req["auth"])  # the secret goes only in the form body

    def test_token_is_cached_until_shortly_before_expiry(self):
        clock = _Clock()
        replies = [(200, {"access_token": "AT1", "expires_in": 3600}),
                   (200, {"access_token": "AT2", "expires_in": 3600})]
        with _TokenServer(replies) as srv:
            cc = ClientCredentials("cid", "s", token_url=srv.url, clock=clock)
            self.assertEqual(cc.token(), "AT1")
            clock.t += 3000
            self.assertEqual(cc.token(), "AT1")   # still valid
            clock.t += 560                        # within the 60 s margin
            self.assertEqual(cc.token(), "AT2")
        self.assertEqual(len(srv.seen), 2)

    def test_rejected_client_is_an_auth_error_without_the_secret(self):
        for status in (400, 401, 403):
            with _TokenServer([(status, {"error": "invalid_client"})]) as srv:
                cc = ClientCredentials("cid", "csecret", token_url=srv.url)
                with self.assertRaises(AuthError, msg=status) as ctx:
                    cc.token()
            self.assertNotIn("csecret", str(ctx.exception))

    def test_malformed_token_replies_are_auth_errors(self):
        for body in ({}, {"access_token": ""}, {"access_token": 42},
                     {"access_token": "a b"}, {"access_token": "a\r\nX: y"}):
            with _TokenServer([(200, body)]) as srv:
                cc = ClientCredentials("cid", "s", token_url=srv.url)
                with self.assertRaises(AuthError, msg=body):
                    cc.token()

    def test_missing_or_silly_expiry_is_bounded(self):
        clock = _Clock()
        replies = [(200, {"access_token": "AT1", "expires_in": "never"}),
                   (200, {"access_token": "AT2", "expires_in": 10 ** 9})]
        with _TokenServer(replies) as srv:
            cc = ClientCredentials("cid", "s", token_url=srv.url, clock=clock)
            cc.token()
            clock.t += 301                 # unknown expiry: treated as short
            self.assertEqual(cc.token(), "AT2")
            clock.t += 3600                # capped at one hour
            self.assertLess(cc._expires, clock.t)


# ---------------------------------------------- requests with OAuth tokens
class TestOAuthRequests(unittest.TestCase):
    def _client(self, tokens):
        cc = ClientCredentials("cid", "s")
        it = iter(tokens)
        cc.token = lambda: next(it)                      # type: ignore[assignment]
        cc.invalidate = lambda: None                     # type: ignore[assignment]
        return Confluence(f"https://api.atlassian.com/ex/confluence/{CLOUD}/wiki",
                          oauth=cc)

    @patch("bailey._auth._http.request")
    def test_minted_token_is_sent_as_bearer(self, mock_req):
        mock_req.return_value = {"results": []}
        self._client(["AT1"]).spaces()
        self.assertEqual(mock_req.call_args.kwargs["bearer"], "AT1")
        self.assertIsNone(mock_req.call_args.kwargs.get("basic"))

    @patch("bailey._auth._http.request")
    def test_401_mints_a_new_token_and_retries_once(self, mock_req):
        expired = AuthError("HTTP 401: expired")
        expired.status = 401
        mock_req.side_effect = [expired, {"results": []}]
        self._client(["AT1", "AT2"]).spaces()
        self.assertEqual([c.kwargs["bearer"] for c in mock_req.call_args_list],
                         ["AT1", "AT2"])

    @patch("bailey._auth._http.request")
    def test_second_401_is_not_retried_again(self, mock_req):
        e = AuthError("HTTP 401: nope")
        e.status = 401
        mock_req.side_effect = [e, e]
        with self.assertRaises(AuthError):
            self._client(["AT1", "AT2", "AT3"]).spaces()
        self.assertEqual(mock_req.call_count, 2)

    @patch("bailey._auth._http.request")
    def test_403_missing_scope_is_not_retried(self, mock_req):
        e = AuthError("HTTP 403: scope does not match")
        e.status = 403
        mock_req.side_effect = [e]
        with self.assertRaises(AuthError):
            self._client(["AT1", "AT2"]).spaces()
        self.assertEqual(mock_req.call_count, 1)

    @patch("bailey._auth._http.request")
    def test_static_token_path_is_unchanged(self, mock_req):
        mock_req.return_value = {"results": []}
        Confluence("https://acme.atlassian.net", basic=("me@x.com", "tok")).spaces()
        kw = mock_req.call_args.kwargs
        self.assertEqual(kw["basic"], ("me@x.com", "tok"))
        self.assertIsNone(kw["bearer"])


class TestGatewayUrl(unittest.TestCase):
    def test_gateway_urls(self):
        self.assertEqual(_auth.gateway_base("confluence", CLOUD),
                         f"https://api.atlassian.com/ex/confluence/{CLOUD}/wiki")
        self.assertEqual(_auth.gateway_base("jira", CLOUD),
                         f"https://api.atlassian.com/ex/jira/{CLOUD}")


if __name__ == "__main__":
    unittest.main()
