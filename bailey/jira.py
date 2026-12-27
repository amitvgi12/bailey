"""bailey.jira — minimal Jira adapter (Cloud and Data Center).

Written against Atlassian's public Jira REST API v2. Deliberately small:
it exists to prove bailey is a *pattern*, not a single tool. Same auth
convention as the Confluence adapter.

Env vars (rules in bailey/_auth.py):
    BAILEY_JIRA_URL            e.g. https://your-site.atlassian.net
    BAILEY_JIRA_TOKEN          API token (cloud), PAT (DC), or a scoped
                               service-account token (with CLOUD_ID)
    BAILEY_JIRA_EMAIL          set ONLY for Basic auth (cloud)
    BAILEY_JIRA_CLOUD_ID       service accounts: the site's cloud ID
    BAILEY_JIRA_CLIENT_ID      service-account OAuth credential
    BAILEY_JIRA_CLIENT_SECRET  (with CLOUD_ID; no TOKEN)
"""
from __future__ import annotations

import os
import re

from . import _auth, _http
from ._http import UsageError

# Keys and ids go into URL paths: PROJ-123 (any case, as Jira accepts) or a
# numeric issue id, and nothing that could reach another endpoint.
_ISSUE = re.compile(r"[A-Za-z][A-Za-z0-9_]*-[0-9]+|[0-9]+", re.ASCII)


def _issue(value) -> str:
    value = str(value)
    if not _ISSUE.fullmatch(value):
        raise UsageError(f"invalid issue key {value!r}: expected e.g. OPS-42 "
                         "or a numeric issue id")
    return value


class Jira:
    def __init__(self, base_url: str, *, bearer: str | None = None,
                 basic: tuple[str, str] | None = None,
                 oauth: _auth.ClientCredentials | None = None):
        self.base = base_url.rstrip("/")
        self.api = self.base + "/rest/api/2"
        self._auth = {"bearer": bearer, "basic": basic}
        self._oauth = oauth

    @classmethod
    def from_env(cls, env=None) -> "Jira":
        env = env if env is not None else os.environ
        base, static, oauth = _auth.from_env(env, "JIRA", "jira")
        return cls(base, oauth=oauth, **static)

    def _req(self, method: str, path: str, **kw):
        return _auth.send(method, self.api + path, self._auth, self._oauth, **kw)

    @property
    def search_path(self) -> str:
        # Cloud is removing /search (Atlassian CHANGE-2046); its replacement
        # returns isLast/nextPageToken instead of total. Data Center keeps /search.
        return "/search/jql" if _auth.is_cloud(self.base) else "/search"

    def get_issue(self, key: str, fields: str = "summary,status,assignee,description"):
        key = _issue(key)
        return self._req("GET", f"/issue/{key}", params={"fields": fields})

    def search(self, jql: str, limit: int = 25):
        return self._req("POST", self.search_path, is_read=True,
                         json_body={"jql": jql, "maxResults": limit,
                                    "fields": ["summary", "status", "assignee"]})

    def add_comment(self, key: str, body: str, dry_run: bool = False):
        key = _issue(key)
        if dry_run:
            return {"dry_run": True, "would_send": {"body": body},
                    "issue": key}
        return _http.require_id(
            self._req("POST", f"/issue/{key}/comment", json_body={"body": body}),
            "comment")
