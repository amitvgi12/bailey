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
from html.parser import HTMLParser

from . import _auth, _http
from ._http import (ApiError, AuthError, BridgeError, ConflictError,
                    NotFoundError, UsageError)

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
    """The current storage body, for an update that does not change it."""
    value = ((content.get("body") or {}).get("storage") or {}).get("value")
    if not isinstance(value, str):
        raise ApiError(0, "Confluence did not return the page body, so an update "
                          "without --file would blank the page")
    return value


_BLOCK_TAGS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
               "table", "ul", "ol", "blockquote", "pre"}
_CODE_TAG = "ac:plain-text-body"    # the body of a code or noformat macro
_CDATA = "<![CDATA["


def _escape_cdata(storage: str) -> str:
    """Turn CDATA sections into escaped text, which HTMLParser does not drop."""
    out, pos = [], 0
    while (start := storage.find(_CDATA, pos)) >= 0:
        end = storage.find("]]>", start)
        if end < 0:
            break
        out += storage[pos:start], html.escape(storage[start + len(_CDATA):end],
                                               quote=False)
        pos = end + len("]]>")
    return "".join(out) + storage[pos:]


class _TextExtractor(HTMLParser):
    """Minimal storage-format → plain text conversion. Stdlib only.

    Prose is trimmed line by line. Code keeps its indentation and blank lines,
    because YAML and Python change meaning without them.
    """

    def __init__(self):
        super().__init__()
        self.blocks: list[tuple[bool, list[str]]] = [(False, [])]   # (is code, parts)

    def handle_data(self, data):
        self.blocks[-1][1].append(data)

    def handle_starttag(self, tag, attrs):
        if tag == _CODE_TAG:
            self.blocks.append((True, []))
        elif tag in _BLOCK_TAGS:
            self.handle_data("\n")

    def handle_endtag(self, tag):
        if tag == _CODE_TAG:
            self.blocks.append((False, []))

    def text(self) -> str:
        out = []
        for is_code, parts in self.blocks:
            raw = "".join(parts)
            if is_code:
                out.append(raw.strip("\r\n"))
            else:
                out += (line.strip() for line in raw.splitlines())
        return "\n".join(text for text in out if text)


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

    def _get_spaces(self, params: dict) -> tuple[dict, list[dict]]:
        reply = self._req_v2("GET", "/spaces", params=params)
        results = reply.get("results") if isinstance(reply, dict) else None
        if not isinstance(results, list) or \
                not all(isinstance(s, dict) for s in results):
            raise ApiError(0, "unexpected reply: not a list of Confluence spaces")
        return reply, [_v1_space(s) for s in results]

    def page_text(self, page_id: str) -> dict:
        page = self._content(page_id)
        storage = (page.get("body", {}).get("storage", {}) or {}).get("value", "")
        extractor = _TextExtractor()
        extractor.feed(_escape_cdata(storage))
        return {
            "id": page.get("id"),
            "title": page.get("title"),
            "version": page.get("version", {}).get("number"),
            "text": extractor.text(),
        }

    def search(self, cql: str, limit: int = 25):
        return self._req("GET", "/content/search",
                         params={"cql": cql, "limit": limit})

    def spaces(self, limit: int = 25):
        if not self.cloud:
            return self._req("GET", "/space", params={"limit": limit})
        reply, results = self._get_spaces({"limit": limit})
        return {**reply, "results": results,
                "start": 0, "limit": limit, "size": len(results)}

    def _space_by_key(self, key: str) -> dict:
        """The one space with this key. Never another one: a write follows."""
        _, found = self._get_spaces({"keys": key})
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
