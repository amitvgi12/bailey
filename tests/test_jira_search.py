"""Jira search endpoint selection, and version consistency.

Jira Cloud is removing /rest/api/2/search (Atlassian CHANGE-2046) in favour of
/rest/api/2/search/jql. Data Center keeps the original endpoint.
"""
import pathlib
import re
import unittest
from unittest.mock import patch

import bailey
from bailey import __main__ as cli
from bailey import _http
from bailey.jira import Jira

CLOUD = "1a11d016-8984-4c3e-b9ab-142dd06acb1b"


class TestSearchEndpoint(unittest.TestCase):
    def _search(self, base):
        with patch("bailey._http.request", return_value={"issues": []}) as req:
            Jira(base, bearer="t").search("project = OPS", limit=7)
        (method, url), kw = req.call_args
        return method, url, kw["json_body"]

    def test_cloud_site_uses_search_jql(self):
        method, url, body = self._search("https://acme.atlassian.net/")
        self.assertEqual((method, url),
                         ("POST", "https://acme.atlassian.net/rest/api/2/search/jql"))
        self.assertEqual(body, {"jql": "project = OPS", "maxResults": 7,
                                "fields": ["summary", "status", "assignee"]})

    def test_gateway_uses_search_jql(self):
        base = f"https://api.atlassian.com/ex/jira/{CLOUD}"
        self.assertEqual(self._search(base)[1], base + "/rest/api/2/search/jql")

    def test_data_center_keeps_search(self):
        for base in ("https://jira.corp.example.com",
                     "https://corp.example.com/jira",
                     # Only the real host counts, not a lookalike or a path.
                     "https://acme.atlassian.net.example.com",
                     "https://corp.example.com/acme.atlassian.net"):
            self.assertEqual(self._search(base)[1], base + "/rest/api/2/search", base)


class TestVersion(unittest.TestCase):
    def test_one_version_everywhere(self):
        root = pathlib.Path(__file__).resolve().parent.parent
        text = (root / "pyproject.toml").read_text(encoding="utf-8")
        packaged = re.search(r'(?m)^version = "([^"]+)"', text).group(1)
        self.assertEqual(bailey.__version__, packaged)
        self.assertEqual(cli.__version__, packaged)
        self.assertIn(f"bailey/{packaged} ", _http.USER_AGENT)


if __name__ == "__main__":
    unittest.main()
