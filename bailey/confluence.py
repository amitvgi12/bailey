"""bailey.confluence — Confluence adapter (Cloud and Data Center).

Written against Atlassian's public Confluence REST API (`/rest/api/content`).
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

import os
import re
from html.parser import HTMLParser

from . import _auth, _http
from ._http import ConflictError, UsageError

# Ids go into URL paths: anything but ASCII digits could reach another endpoint.
_PAGE_ID = re.compile(r"[0-9]+", re.ASCII)


def _page_id(value, what: str = "page id") -> str:
    value = str(value)
    if not _PAGE_ID.fullmatch(value):
        raise UsageError(f"invalid {what} {value!r}: expected digits only")
    return value

_BLOCK_TAGS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
               "table", "ul", "ol", "blockquote", "pre"}


class _TextExtractor(HTMLParser):
    """Minimal storage-format → plain text conversion. Stdlib only."""

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def text(self) -> str:
        raw = "".join(self.parts)
        lines = [ln.strip() for ln in raw.splitlines()]
        return "\n".join(ln for ln in lines if ln)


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

    # ---------------------------------------------------------------- read
    def get_page(self, page_id: str, expand: str = "body.storage,version,space"):
        page_id = _page_id(page_id)
        return self._req("GET", f"/content/{page_id}", params={"expand": expand})

    def page_text(self, page_id: str) -> dict:
        page = self.get_page(page_id)
        storage = (page.get("body", {}).get("storage", {}) or {}).get("value", "")
        extractor = _TextExtractor()
        extractor.feed(storage)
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
        return self._req("GET", "/space", params={"limit": limit})

    # --------------------------------------------------------------- write
    def create_page(self, space_key: str, title: str, storage_body: str,
                    parent_id: str | None = None, dry_run: bool = False) -> dict:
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
        current = self.get_page(page_id)
        live_version = current.get("version", {}).get("number", 0)
        if expect_version is not None and expect_version != live_version:
            raise ConflictError(
                f"page {page_id}: expected v{expect_version}, live is "
                f"v{live_version} — someone edited it; re-read before writing"
            )
        payload: dict = {
            "type": "page",
            "title": title or current.get("title"),
            "version": {"number": live_version + 1,
                        "minorEdit": minor_edit},
        }
        if message:
            payload["version"]["message"] = message
        if storage_body is not None:
            payload["body"] = {"storage": {"value": storage_body,
                                           "representation": "storage"}}
        else:
            existing = (current.get("body", {}).get("storage", {}) or {})
            payload["body"] = {"storage": {"value": existing.get("value", ""),
                                           "representation": "storage"}}
        if dry_run:
            return {"dry_run": True, "would_send": payload,
                    "live_version": live_version}
        return _http.require_id(
            self._req("PUT", f"/content/{page_id}", json_body=payload),
            "update-page")
