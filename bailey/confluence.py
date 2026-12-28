"""bailey.confluence — Confluence adapter (Cloud and Data Center).

Cloud uses REST v2 (`/api/v2`), because Atlassian is removing the v1 content
and space endpoints there; only CQL search stays on v1. Data Center has only v1
(`/rest/api`). Cloud replies are given the v1 field names, so that agents see
one shape: `type`, `space.key`, `version.when` and `version.by.accountId`.

Auth, per Atlassian's public docs (see bailey/_auth.py for the rules):
- Cloud: email + API token via HTTP Basic.
- Data Center/Server: Personal Access Token via Bearer.
- Cloud service account: scoped token, or OAuth 2.0 client credentials,
  through the api.atlassian.com gateway.

Env vars:
    BAILEY_CONFLUENCE_URL            e.g. https://your-site.atlassian.net/wiki
                                     or   https://confluence.your-company.com
    BAILEY_CONFLUENCE_TOKEN          API token (cloud), PAT (DC), or a scoped
                                     service-account token (with CLOUD_ID)
    BAILEY_CONFLUENCE_EMAIL          set ONLY for Basic auth (cloud)
    BAILEY_CONFLUENCE_CLOUD_ID       service accounts: the site's cloud ID
    BAILEY_CONFLUENCE_CLIENT_ID      service-account OAuth credential
    BAILEY_CONFLUENCE_CLIENT_SECRET  (with CLOUD_ID; no TOKEN)
"""
from __future__ import annotations

import html
import os
import re

from . import _auth, _http
from ._http import (ApiError, AuthError, BridgeError, ConflictError,
                    NotFoundError, UsageError)
from ._paging import collect, deadline, next_link
from ._text import storage_to_text

# Ids go into URL paths: anything but ASCII digits could reach another endpoint.
_PAGE_ID = re.compile(r"[0-9]+", re.ASCII)


def _page_id(value, what: str = "page id") -> str:
    value = str(value)
    if not _PAGE_ID.fullmatch(value):
        raise UsageError(f"invalid {what} {value!r}: expected digits only")
    return value


def _space_key(value: str) -> str:
    # v2 looks a key up in a comma-separated filter: "A,B" would name two spaces.
    if not value.strip() or "," in value:
        raise UsageError(f"invalid space key {value!r}")
    return value


# v2 returns these from a plain GET; v1 answered 404.
_HIDDEN_STATUSES = ("trashed", "deleted", "draft")
_MINOR_WARNING = ("the page is not marked as a minor edit: Confluence Cloud's v2 "
                  "API has no minor-edit field, so watchers may be notified")


def _space_id(value) -> str:
    value = str(value)
    if not _PAGE_ID.fullmatch(value):
        raise ApiError(0, "Confluence returned a space id that is not a number")
    return value


def _v1_space(space: dict) -> dict:
    if not isinstance(space, dict):
        raise ApiError(0, "unexpected reply: not a Confluence space")
    return {**space, "id": int(_space_id(space.get("id")))}


def _v1_content(content: dict, kind: str, space: dict | None = None) -> dict:
    """Add the v1 field names to a v2 page or blog post."""
    out = {**content, "type": kind}
    # Lenient on purpose: this also runs after a write that has already happened.
    if space is None and _PAGE_ID.fullmatch(str(content.get("spaceId"))):
        space = {"id": int(content["spaceId"])}
    if space is not None:
        out["space"] = space
    version = content.get("version")
    if isinstance(version, dict):
        out["version"] = version = dict(version)
        if "createdAt" in version:
            version["when"] = version["createdAt"]
        if "authorId" in version:
            version["by"] = {"accountId": version["authorId"]}
    return out


def _live_body(content: dict) -> str:
    """The storage body. A reply without one must not pass for an empty page."""
    value = ((content.get("body") or {}).get("storage") or {}).get("value")
    if not isinstance(value, str):
        raise ApiError(0, "Confluence did not return the body")
    return value


def _text_to_storage(text: str) -> str:
    """Plain text as paragraphs. Markup in it is shown, never interpreted."""
    paragraphs = re.split(r"\n\s*\n", "\n".join(text.strip().splitlines()))
    return "".join("<p>" + html.escape(p, quote=False).replace("\n", "<br />") + "</p>"
                   for p in paragraphs)


def _comment(comment: dict, kind: str, parent, author, when, about, resolution,
             warnings: list[str]) -> dict:
    """What an agent needs of one comment, the same on Cloud and Data Center."""
    text, left_out = storage_to_text(_live_body(comment))
    warnings += (f"comment {comment.get('id')}: {w}" for w in left_out)
    optional = {"reply_to": parent, "about": about, "resolution": resolution}
    return {"id": comment.get("id"), "kind": kind, "author": author, "when": when,
            "text": text, **{k: v for k, v in optional.items() if v}}


class Confluence:
    def __init__(self, base_url: str, *, bearer: str | None = None,
                 basic: tuple[str, str] | None = None,
                 oauth: _auth.ClientCredentials | None = None):
        base = base_url.rstrip("/")
        # Atlassian cloud serves Confluence under /wiki; add it if missing.
        if ".atlassian.net" in base and not base.endswith("/wiki"):
            base += "/wiki"
        self.base = base
        self.api = base + "/rest/api"
        self.api_v2 = base + "/api/v2"
        self.cloud = _auth.is_cloud(base)
        self._auth = {"bearer": bearer, "basic": basic}
        self._oauth = oauth

    # ---------------------------------------------------------------- auth
    @classmethod
    def from_env(cls, env=None) -> "Confluence":
        env = env if env is not None else os.environ
        base, static, oauth = _auth.from_env(env, "CONFLUENCE", "confluence")
        return cls(base, oauth=oauth, **static)

    def _req(self, method: str, path: str, **kw):
        return _auth.send(method, self.api + path, self._auth, self._oauth, **kw)

    def _req_v2(self, method: str, path: str, **kw):
        return _auth.send(method, self.api_v2 + path, self._auth, self._oauth, **kw)

    # ---------------------------------------------------------------- read
    def get_page(self, page_id: str):
        page = self._content(page_id)
        if self.cloud and page.get("spaceId") is not None:
            space_id = _space_id(page["spaceId"])
            try:
                page["space"] = _v1_space(self._req_v2("GET", f"/spaces/{space_id}"))
            except (AuthError, NotFoundError) as e:
                page["warnings"] = [f"space key and name are missing ({e}); a scoped "
                                    "token needs the read:space:confluence scope"]
        return page

    def _content(self, page_id: str) -> dict:
        """A page (on Cloud, else a blog post) with its storage body and version."""
        page_id = _page_id(page_id)
        if not self.cloud:
            return self._req("GET", f"/content/{page_id}",
                             params={"expand": "body.storage,version,space"})
        try:
            found, kind = self._get_v2("pages", page_id), "page"
        except NotFoundError as not_a_page:
            try:
                found, kind = self._get_v2("blogposts", page_id), "blogpost"
            except NotFoundError:
                raise not_a_page from None
        if found.get("status") in _HIDDEN_STATUSES:
            raise NotFoundError(f"{kind} {page_id} is not published: its status is "
                                f"{found['status']}")
        return _v1_content(found, kind)

    def _get_v2(self, collection: str, page_id: str) -> dict:
        reply = self._req_v2("GET", f"/{collection}/{page_id}",
                             params={"body-format": "storage"})
        if not isinstance(reply, dict) or not reply.get("id"):
            raise ApiError(0, "unexpected reply: not a Confluence page")
        return reply

    def _list(self, req, path: str, limit: int, params: dict | None = None,
              end: float | None = None) -> dict:
        """A Confluence list, from `req`: self._req or self._req_v2."""
        return collect(lambda size, position: req(
            "GET", path, params={**(params or {}), "limit": size, **position}),
            limit, "results", next_link, end)

    def page_text(self, page_id: str) -> dict:
        page = self._content(page_id)
        text, warnings = storage_to_text(_live_body(page))
        status = page.get("status")
        if status not in (None, "current"):
            warnings.insert(0, f"this page is {status}, so it may be out of date")
        return {
            "id": page.get("id"),
            "title": page.get("title"),
            "status": status,
            "version": page.get("version", {}).get("number"),
            "text": text,
            **({"warnings": warnings} if warnings else {}),
        }

    def search(self, cql: str, limit: int = 25):
        return self._v1_list(self._list(self._req, "/content/search", limit,
                                        {"cql": cql}), limit)

    def spaces(self, limit: int = 25):
        if not self.cloud:
            return self._v1_list(self._list(self._req, "/space", limit), limit)
        reply = self._list(self._req_v2, "/spaces", limit)
        reply["results"] = [_v1_space(s) for s in reply["results"]]
        return self._v1_list(reply, limit)

    @staticmethod
    def _v1_list(reply: dict, limit: int) -> dict:
        """The v1 fields, for the whole list and not for its last page."""
        return {**reply, "start": 0, "limit": limit, "size": len(reply["results"])}

    def comments(self, page_id: str, limit: int = 25) -> dict:
        """Page and inline comments, each followed by its replies."""
        page_id = _page_id(page_id)
        found, warnings = (self._comments_v2 if self.cloud
                           else self._comments_v1)(page_id, limit)
        if len(found) > limit:
            found = found[:limit]
            warnings.insert(0, f"only the first {limit} are shown and there are more; "
                               "raise --limit to see them")
        return {"results": found, **({"warnings": warnings} if warnings else {})}

    def _comments_v1(self, page_id: str, limit: int) -> tuple[list[dict], list[str]]:
        reply = self._list(self._req, f"/content/{page_id}/child/comment", limit + 1, {
            "depth": "all", "expand": "body.storage,history,ancestors,"
                                      "extensions.inlineProperties,extensions.resolution"})
        found: list[dict] = []
        warnings = reply.get("warnings", []) if len(reply["results"]) <= limit else []
        for c in reply["results"]:
            more, history = c.get("extensions") or {}, c.get("history") or {}
            ancestors = c.get("ancestors") or [{}]
            found.append(_comment(
                c, "footer" if more.get("location") in (None, "footer") else "inline",
                ancestors[-1].get("id"),
                (history.get("createdBy") or {}).get("displayName"),
                history.get("createdDate"),
                (more.get("inlineProperties") or {}).get("originalSelection"),
                (more.get("resolution") or {}).get("status"), warnings))
        return found, warnings

    def _comments_v2(self, page_id: str, limit: int) -> tuple[list[dict], list[str]]:
        # One request for each comment: v2 lists replies only by their parent.
        found: list[dict] = []
        warnings: list[str] = []
        seen = set()
        end = deadline()    # one for all of these requests

        def fetch(path: str) -> list[dict]:
            size = limit + 1 - len(found)
            reply = self._list(self._req_v2, path, size, {"body-format": "storage"},
                               end)
            if len(reply["results"]) < size:
                warnings.extend(reply.get("warnings", []))
            return reply["results"][::-1]   # a stack: the first one on top

        try:
            waiting, on = fetch(f"/pages/{page_id}/footer-comments"), "pages"
        except NotFoundError as not_a_page:
            try:
                waiting, on = fetch(f"/blogposts/{page_id}/footer-comments"), "blogposts"
            except NotFoundError:
                raise not_a_page from None
        for kind in ("footer", "inline"):
            if kind == "inline" and len(found) <= limit:
                waiting = fetch(f"/{on}/{page_id}/inline-comments")
            stack = [(c, None) for c in waiting]
            while stack and len(found) <= limit:
                c, parent = stack.pop()
                cid = str(c.get("id"))
                if not _PAGE_ID.fullmatch(cid):
                    raise ApiError(0, "Confluence returned a comment id that is not "
                                      "a number")
                if cid in seen:
                    continue
                seen.add(cid)
                version = c.get("version") or {}
                found.append(_comment(
                    c, kind, parent, version.get("authorId"), version.get("createdAt"),
                    (c.get("properties") or {}).get("inlineOriginalSelection"),
                    c.get("resolutionStatus"), warnings))
                if len(found) <= limit:
                    stack += ((r, cid) for r in fetch(f"/{kind}-comments/{cid}/children"))
        return found, warnings

    def _space_by_key(self, key: str) -> dict:
        """The one space with this key. Never another one: a write follows."""
        reply = self._list(self._req_v2, "/spaces", 25, {"keys": key})
        found = [_v1_space(s) for s in reply["results"]]
        for field in ("key", "currentActiveAlias"):
            for space in found:
                if str(space.get(field)).casefold() == key.casefold():
                    return space
        raise NotFoundError(f"space {key!r} does not exist, or you cannot see it")

    # --------------------------------------------------------------- write
    def create_page(self, space_key: str, title: str, storage_body: str,
                    parent_id: str | None = None, dry_run: bool = False) -> dict:
        if self.cloud:
            return self._create_page_v2(space_key, title, storage_body,
                                        parent_id, dry_run)
        payload = {
            "type": "page",
            "title": title,
            "space": {"key": space_key},
            "body": {"storage": {"value": storage_body,
                                 "representation": "storage"}},
        }
        if parent_id:
            payload["ancestors"] = [{"id": _page_id(parent_id, "parent id")}]
        if dry_run:
            return {"dry_run": True, "would_send": payload}
        return _http.require_id(self._req("POST", "/content", json_body=payload),
                                "create-page")

    def _create_page_v2(self, space_key, title, storage_body, parent_id, dry_run):
        space_key = _space_key(space_key)
        if parent_id:
            parent_id = _page_id(parent_id, "parent id")
        space = self._space_by_key(space_key)
        payload = {
            "spaceId": str(space["id"]),
            "status": "current",
            "title": title,
            "body": {"representation": "storage", "value": storage_body},
        }
        if parent_id:   # without one, Confluence uses the space homepage
            payload["parentId"] = parent_id
        if dry_run:
            return {"dry_run": True, "would_send": payload}
        page = _http.require_id(self._req_v2("POST", "/pages", json_body=payload),
                                "create-page")
        return _v1_content(page, "page", space)

    def update_page(self, page_id: str, *, storage_body: str | None = None,
                    title: str | None = None, expect_version: int | None = None,
                    message: str = "", minor_edit: bool = False,
                    dry_run: bool = False) -> dict:
        """Optimistic-concurrency update.

        Fetches the live version first. If `expect_version` is given and the
        live version differs, raises ConflictError instead of overwriting —
        the safety rail that makes this usable by autonomous agents.
        """
        page_id = _page_id(page_id)
        current = self._get_v2("pages", page_id) if self.cloud \
            else self._content(page_id)
        if self.cloud and current.get("status") != "current":
            # A PUT would restore a trashed page and drop the new body.
            raise BridgeError(f"page {page_id} has the status "
                              f"{current.get('status')!r}, not 'current': nothing "
                              "was written; restore it in Confluence first")
        live_version = current.get("version", {}).get("number", 0)
        if expect_version is not None and expect_version != live_version:
            raise ConflictError(
                f"page {page_id}: expected v{expect_version}, live is "
                f"v{live_version} — someone edited it; re-read before writing"
            )
        body = storage_body if storage_body is not None else _live_body(current)
        if self.cloud:
            return self._put_v2(page_id, title or current.get("title"), body,
                                live_version, message, minor_edit, dry_run)
        payload: dict = {
            "type": "page",
            "title": title or current.get("title"),
            "version": {"number": live_version + 1,
                        "minorEdit": minor_edit},
        }
        if message:
            payload["version"]["message"] = message
        payload["body"] = {"storage": {"value": body,
                                       "representation": "storage"}}
        if dry_run:
            return {"dry_run": True, "would_send": payload,
                    "live_version": live_version}
        return _http.require_id(
            self._req("PUT", f"/content/{page_id}", json_body=payload),
            "update-page")

    def _put_v2(self, page_id, title, body, live_version, message, minor_edit,
                dry_run) -> dict:
        payload: dict = {
            "id": page_id,
            "status": "current",
            "title": title,
            "version": {"number": live_version + 1},
            "body": {"representation": "storage", "value": body},
        }
        if message:
            payload["version"]["message"] = message
        warnings = {"warnings": [_MINOR_WARNING]} if minor_edit else {}
        if dry_run:
            return {"dry_run": True, "would_send": payload,
                    "live_version": live_version, **warnings}
        page = _http.require_id(
            self._req_v2("PUT", f"/pages/{page_id}", json_body=payload),
            "update-page")
        return {**_v1_content(page, "page"), **warnings}

    def add_comment(self, page_id: str, text: str, dry_run: bool = False) -> dict:
        """Add a comment to a page. `text` is plain text, not storage format."""
        page_id = _page_id(page_id)
        body = {"representation": "storage", "value": _text_to_storage(text)}
        if self.cloud:
            req, path = self._req_v2, "/footer-comments"
            payload = {"pageId": page_id, "body": body}
        else:
            req, path = self._req, "/content"
            payload = {"type": "comment", "container": {"id": page_id, "type": "page"},
                       "body": {"storage": body}}
        if dry_run:
            return {"dry_run": True, "would_send": payload}
        return _http.require_id(req("POST", path, json_body=payload), "comment")
