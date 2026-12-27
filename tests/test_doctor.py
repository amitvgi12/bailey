"""bailey doctor: a read-only self-check that never prints a setting's value."""
import contextlib
import io
import json
import unittest
from unittest.mock import patch

from bailey import __main__ as cli
from bailey import _auth, _http
from bailey._http import ApiError, AuthError

CLOUD_ID = "1a11d016-8984-4c3e-b9ab-142dd06acb1b"
SITE = {"BAILEY_CONFLUENCE_URL": "https://acme.atlassian.net/wiki",
        "BAILEY_CONFLUENCE_EMAIL": "me@acme.example",
        "BAILEY_CONFLUENCE_TOKEN": "SECRETTOKEN",
        "BAILEY_JIRA_URL": "https://acme.atlassian.net",
        "BAILEY_JIRA_EMAIL": "me@acme.example",
        "BAILEY_JIRA_TOKEN": "SECRETTOKEN"}
DATA_CENTER = {"BAILEY_CONFLUENCE_URL": "https://wiki.corp.example",
               "BAILEY_CONFLUENCE_TOKEN": "SECRETTOKEN",
               "BAILEY_JIRA_URL": "https://jira.corp.example",
               "BAILEY_JIRA_TOKEN": "SECRETTOKEN"}
SCOPED = {"BAILEY_CONFLUENCE_CLOUD_ID": CLOUD_ID,
          "BAILEY_CONFLUENCE_TOKEN": "SECRETTOKEN",
          "BAILEY_JIRA_CLOUD_ID": CLOUD_ID, "BAILEY_JIRA_TOKEN": "SECRETTOKEN"}


def _http_error(status, text="no"):
    err = AuthError(f"HTTP {status}: {text}")
    err.status = status
    return err


class DoctorCase(unittest.TestCase):
    def run_doctor(self, env, replies=None):
        """Run the CLI. `replies` maps a URL fragment to a reply or an exception."""
        self.sent = []

        def server(method, url, **kw):
            self.sent.append((method, url))
            for fragment, reply in (replies or {}).items():
                if fragment in url:
                    if isinstance(reply, Exception):
                        raise reply
                    return reply
            if url.endswith("/user/current"):
                return {"type": "known", "displayName": "PRIVATE NAME"}
            if url.endswith("/myself"):
                return {"accountId": "PRIVATE ID"}
            return {"results": [{"title": "PRIVATE TITLE"}],
                    "issues": [{"key": "PRIVATE-1"}]}

        out, err, code = io.StringIO(), io.StringIO(), 0
        with patch.dict("os.environ", env, clear=True), \
                patch("bailey._http.request", server), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                cli.main(["doctor"])
            except SystemExit as e:
                code = e.code or 0
        self.assertEqual(err.getvalue(), "")
        self.output = out.getvalue()
        for private in ("SECRET", "PRIVATE", "me@acme", "acme.atlassian", CLOUD_ID):
            self.assertNotIn(private, self.output)
        return code, json.loads(self.output)

    @staticmethod
    def results(product):
        return {c["name"]: c["ok"] for c in product["checks"]}


class TestHealthy(DoctorCase):
    def test_all_checks_pass_on_cloud_and_data_center(self):
        for env, kind, auth in ((SITE, "cloud", "basic"),
                                (DATA_CENTER, "self-hosted", "bearer")):
            with self.subTest(kind=kind):
                code, report = self.run_doctor(env)
                self.assertEqual((code, report["ok"], report["problems"]), (0, True, []))
                self.assertEqual(self.results(report["confluence"]), {
                    "login": True, "read spaces": True, "read pages": True,
                    "search": True, "write": None})
                self.assertEqual(self.results(report["jira"]), {
                    "login": True, "read and search issues": True, "write": None})
                for product in ("confluence", "jira"):
                    self.assertEqual((report[product]["type"], report[product]["auth"]),
                                     (kind, auth))

    def test_it_only_reads(self):
        for env in (SITE, DATA_CENTER, SCOPED):
            self.run_doctor(env)
            self.assertEqual({m for m, _ in self.sent}, {"GET"})

    def test_each_product_uses_the_api_its_commands_use(self):
        self.run_doctor(SITE)
        urls = " ".join(u for _, u in self.sent)
        self.assertIn("/wiki/api/v2/pages", urls)
        self.assertIn("/rest/api/2/search/jql", urls)
        self.run_doctor(DATA_CENTER)
        urls = " ".join(u for _, u in self.sent)
        self.assertNotIn("/api/v2/", urls)
        self.assertNotIn("/search/jql", urls)

    def test_a_product_without_settings_is_skipped(self):
        env = {k: v for k, v in SITE.items() if "JIRA" in k}
        code, report = self.run_doctor(env)
        self.assertEqual((code, report["confluence"]), (0, {"configured": False}))

    def test_settings_are_listed_by_name(self):
        _, report = self.run_doctor(SITE)
        self.assertEqual(report["jira"]["settings"], [
            "BAILEY_JIRA_EMAIL", "BAILEY_JIRA_TOKEN", "BAILEY_JIRA_URL"])


class TestReadOnlyIsShown(DoctorCase):
    def test_state(self):
        _, report = self.run_doctor(SITE)
        self.assertIs(report["read_only"], False)
        _, report = self.run_doctor({**SITE, "BAILEY_READ_ONLY": "1"})
        self.assertIs(report["read_only"], True)
        self.assertIn("BAILEY_READ_ONLY", report["jira"]["checks"][-1]["detail"])


class TestProblems(DoctorCase):
    def test_nothing_configured(self):
        code, report = self.run_doctor({})
        self.assertEqual((code, report["ok"], self.sent), (3, False, []))
        self.assertTrue(report["problems"])

    def test_misspelled_settings_fail_with_a_suggestion(self):
        # The user believes writes are refused, and they are not.
        for name, meant in (("BAILEY_READONLY", "BAILEY_READ_ONLY"),
                            ("BAILY_READ_ONLY", "BAILEY_READ_ONLY"),
                            ("bailey_read_only", "BAILEY_READ_ONLY"),
                            ("BAILEY_JIRA_TOKN", "BAILEY_JIRA_TOKEN")):
            with self.subTest(name=name):
                code, report = self.run_doctor({**SITE, name: "SECRET"})
                self.assertEqual((code, report["ok"]), (3, False))
                self.assertIn(name, report["problems"][0])
                self.assertIn(meant, report["problems"][0])

    def test_other_programs_variables_are_ignored(self):
        code, _ = self.run_doctor({**SITE, "PATH": "/bin", "READ_ONLY": "1",
                                   "JIRA_TOKEN": "SECRET", "CONFLUENCE_URL": "x",
                                   "CONFLUENCE_CLIENT_SECRET": "SECRET"})
        self.assertEqual(code, 0)

    def test_incomplete_settings(self):
        code, report = self.run_doctor({"BAILEY_JIRA_TOKEN": "SECRETTOKEN"})
        self.assertEqual((code, self.sent), (3, []))
        self.assertEqual(self.results(report["jira"]), {"settings": False})
        self.assertIn("BAILEY_JIRA_URL", report["jira"]["checks"][0]["detail"])

    def test_a_site_that_treats_a_bad_token_as_anonymous_is_a_failed_login(self):
        # Both products answer 200 to an anonymous read, so reads prove nothing.
        code, report = self.run_doctor(SITE, {
            "/user/current": {"type": "anonymous"}, "/myself": _http_error(401)})
        self.assertEqual((code, report["ok"]), (3, False))
        for product in ("confluence", "jira"):
            self.assertEqual(self.results(report[product]), {"login": False})

    def test_an_unreachable_site_is_tried_once_per_product(self):
        code, report = self.run_doctor(SITE, {"https": ApiError(0, "network error: x")})
        self.assertEqual(code, 1)
        self.assertEqual(len(self.sent), 2)
        self.assertIn("network error", report["jira"]["checks"][0]["detail"])

    def test_missing_scope_is_named_and_other_checks_still_run(self):
        code, report = self.run_doctor(SCOPED, {"/api/v2/spaces": _http_error(401)})
        self.assertEqual(code, 3)
        self.assertEqual(report["confluence"]["type"], "cloud gateway")
        self.assertEqual(self.results(report["confluence"]), {
            "read spaces": False, "read pages": True, "search": True, "write": None})
        self.assertIn("read:space:confluence", report["confluence"]["checks"][0]["detail"])

    def test_a_reply_that_is_not_a_list_is_a_failure(self):
        for reply in ({}, [], {"results": "x"}):
            with self.subTest(reply=reply):
                code, report = self.run_doctor(SITE, {"/api/v2/pages": reply})
                self.assertEqual(code, 1)
                self.assertIs(self.results(report["confluence"])["read pages"], False)

    def test_one_broken_product_does_not_hide_the_other(self):
        _, report = self.run_doctor({**SITE, "BAILEY_CONFLUENCE_TOKEN": ""})
        self.assertIs(self.results(report["confluence"])["settings"], False)
        self.assertIs(self.results(report["jira"])["login"], True)


class TestMalformedUrl(unittest.TestCase):
    def test_every_command_gets_a_clear_error_not_a_traceback(self):
        for url in ("wiki.example.com", "ftp://wiki.example.com", "https://",
                    "file:///etc/passwd", "https://[bad"):
            with self.subTest(url=url), self.assertRaisesRegex(AuthError, "_URL"):
                _auth.from_env({"BAILEY_JIRA_URL": url, "BAILEY_JIRA_TOKEN": "t"},
                               "JIRA", "jira")


class TestValuesStayPrivate(DoctorCase):
    """An error can quote a setting; doctor shows the setting's name instead."""

    def test_error_that_quotes_settings(self):
        for text in ("certificate is not valid for 'acme.atlassian.net'",
                     "refused redirect to https://ACME.atlassian.net:443",
                     "unknown user me@acme.example with SECRETTOKEN"):
            with self.subTest(text=text):
                code, report = self.run_doctor(SITE, {"": ApiError(0, text)})
                self.assertEqual(code, 1)
                self.assertIn("BAILEY_CONFLUENCE_",
                              report["confluence"]["checks"][0]["detail"])

    def test_a_value_that_is_part_of_a_name(self):
        env = {"BAILEY_JIRA_URL": "http://jira", "BAILEY_JIRA_TOKEN": "SECRETTOKEN"}
        _, report = self.run_doctor(env, {"": ApiError(0, "no answer from jira")})
        self.assertEqual(report["jira"]["checks"][0]["detail"],
                         "HTTP 0: no answer from <BAILEY_JIRA_URL>")

    def test_missing_ca_bundle(self):
        env = {**DATA_CENTER, "BAILEY_CA_BUNDLE": "/SECRET/ca.pem"}
        with patch.dict("os.environ", env, clear=True):
            with self.assertRaises(AuthError) as ctx:
                _http._ssl_context()
        code, report = self.run_doctor(env, {"": ctx.exception})
        self.assertEqual(code, 3)
        self.assertIn("BAILEY_CA_BUNDLE", report["jira"]["checks"][0]["detail"])


if __name__ == "__main__":
    unittest.main()
