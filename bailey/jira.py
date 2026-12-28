"""bailey.jira — minimal Jira adapter (Cloud and Data Center).

Written against Atlassian's public Jira REST API v2, which takes and returns
text as Jira wiki markup. Same auth convention as the Confluence adapter.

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
from ._http import ApiError, BridgeError, UsageError
from ._paging import collect, next_offset, next_token

# Keys and ids go into URL paths: PROJ-123 (any case, as Jira accepts) or a
# numeric issue id, and nothing that could reach another endpoint.
_ISSUE = re.compile(r"[A-Za-z][A-Za-z0-9_]*-[0-9]+|[0-9]+", re.ASCII)


def _issue(value) -> str:
    value = str(value)
    if not _ISSUE.fullmatch(value):
        raise UsageError(f"invalid issue key {value!r}: expected e.g. OPS-42 "
                         "or a numeric issue id")
    return value


def _show(moves: list[dict]) -> str:
    return "; ".join(f"{m['name']} -> {m['to']} (id {m['id']})" for m in moves) or "none"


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
        reply = collect(lambda size, position: self._req(
            "POST", self.search_path, is_read=True,
            json_body={"jql": jql, "maxResults": size,
                       "fields": ["summary", "status", "assignee"], **position}),
            limit, "issues",
            next_token if _auth.is_cloud(self.base) else next_offset)
        if "startAt" in reply:      # the whole list, not its last page
            reply.update(startAt=0, maxResults=limit)
        return reply

    def comments(self, key: str, limit: int = 25) -> dict:
        """The comments of an issue, oldest first."""
        key = _issue(key)
        reply = collect(lambda size, position: self._req(
            "GET", f"/issue/{key}/comment", params={"maxResults": size, **position}),
            limit, "comments", next_offset)
        warnings = reply.get("warnings")
        return {"results": [{"id": c.get("id"),
                             "author": (c.get("author") or {}).get("displayName"),
                             "when": c.get("created"),
                             "text": c.get("body")} for c in reply["comments"]],
                **({"warnings": warnings} if warnings else {})}

    def transitions(self, key: str) -> dict:
        """The status changes that this issue allows now, to this user."""
        key = _issue(key)
        reply = self._req("GET", f"/issue/{key}/transitions")
        moves = reply.get("transitions") if isinstance(reply, dict) else None
        if not isinstance(moves, list) or not all(isinstance(m, dict) for m in moves):
            raise ApiError(0, "unexpected reply: no list of transitions")
        return {"transitions": [{"id": str(m.get("id")), "name": str(m.get("name")),
                                 "to": str((m.get("to") or {}).get("name"))}
                                for m in moves]}

    def add_comment(self, key: str, body: str, dry_run: bool = False):
        key = _issue(key)
        if dry_run:
            return {"dry_run": True, "would_send": {"body": body},
                    "issue": key}
        return _http.require_id(
            self._req("POST", f"/issue/{key}/comment", json_body={"body": body}),
            "comment")

    def create_issue(self, project: str, issue_type: str, summary: str,
                     description: str | None = None, dry_run: bool = False) -> dict:
        fields: dict = {"project": {"key": project}, "issuetype": {"name": issue_type},
                        "summary": summary}
        if description is not None:
            fields["description"] = description
        payload = {"fields": fields}
        if dry_run:
            return {"dry_run": True, "would_send": payload}
        return _http.require_id(self._req("POST", "/issue", json_body=payload),
                                "create-issue")

    def transition(self, key: str, to: str, dry_run: bool = False) -> dict:
        """Change the status. `to` is a status, or a transition's name or id."""
        key = _issue(key)
        move = self._find_transition(key, to)
        payload = {"transition": {"id": move["id"]}}
        if dry_run:
            return {"dry_run": True, "would_send": payload, "issue": key,
                    "to": move["to"]}
        self._req("POST", f"/issue/{key}/transitions", json_body=payload)
        # Jira answers with no content, so read the status back. The change has
        # been made by now: a failure here must not look like a failed change.
        status, warnings = None, []
        try:
            reply = self.get_issue(key, "status")
            status = reply["fields"]["status"]["name"]
            if status != move["to"]:
                warnings = [f"expected the status {move['to']!r} but it is {status!r}: "
                            "a Jira rule or another user may have changed it"]
        except (BridgeError, LookupError, TypeError) as err:
            warnings = [f"the change was accepted, but the new status could not be "
                        f"read: {err}"]
        return {"key": key, "transition": move["name"], "status": status,
                **({"warnings": warnings} if warnings else {})}

    def _find_transition(self, key: str, to: str) -> dict:
        moves = self.transitions(key)["transitions"]
        want = to.strip().casefold()
        found = [m for m in moves if m["id"] == want] or \
                [m for m in moves if want in (m["name"].casefold(), m["to"].casefold())]
        if len(found) > 1:      # a transition named like its status is the plain one
            found = [m for m in found
                     if m["name"].casefold() == m["to"].casefold()] or found
        if len(found) == 1:
            return found[0]
        problem = "matches more than one change: use an id" if found \
            else "is not possible now"
        raise UsageError(f"{key}: {to!r} {problem}. Available: {_show(found or moves)}")
