"""bailey._paging — lists that are complete up to a limit, or say they are not.

An agent that gets 25 results and no sign of more takes them for all of them.
"""
from __future__ import annotations

import time
import urllib.parse

from ._http import DEFAULT_DEADLINE, ApiError

PAGE_SIZE = 100     # asked for at once; a server may return fewer


def deadline() -> float:
    """When one command must have asked for its last page."""
    return time.monotonic() + DEFAULT_DEADLINE


def collect(fetch, limit: int, key: str, next_position, end: float | None = None) -> dict:
    """Follow the pages of a list until it ends or `limit` is reached.

    `fetch(size, position)` returns one reply, with its items under `key`; the
    first position is {}. `next_position(reply, count)` returns the parameters
    of the next page after `count` items, or None at the end. The result is the
    last reply with every item in it, and `warnings` when there are more.
    """
    items: list[dict] = []
    position: dict = {}
    seen: list = []
    end = deadline() if end is None else end
    while True:
        if time.monotonic() > end:
            raise ApiError(0, f"the list took more than {DEFAULT_DEADLINE:.0f} seconds; "
                              "try again with a lower --limit")
        seen.append(position)
        reply = fetch(min(limit - len(items), PAGE_SIZE), position)
        found = reply.get(key) if isinstance(reply, dict) else None
        if not isinstance(found, list) or not all(isinstance(i, dict) for i in found):
            raise ApiError(0, f"unexpected reply: no list of {key}")
        items += found
        position = next_position(reply, len(items))
        out = {**reply, key: items[:limit]}
        if len(items) > limit or len(items) == limit and position is not None:
            return {**out, "warnings": [f"only the first {limit} are shown and there "
                                        "are more; raise --limit to see them"]}
        if position is None:
            return out
        if not found or not position or position in seen:
            return {**out, "warnings": [f"the list stops at {len(items)}: the server "
                                        "says there are more but does not send them"]}


def next_link(reply: dict, count: int) -> dict | None:
    """Confluence: the position in `_links.next`.

    Only the position is used. The link is the server's text, and following it
    would send the credentials wherever it points.
    """
    link = (reply.get("_links") or {}).get("next")
    if not link:
        return None
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(str(link)).query)
    return next(({name: query[name][0]} for name in ("cursor", "start")
                 if name in query), {})


def next_token(reply: dict, count: int) -> dict | None:
    """Jira Cloud's /search/jql."""
    token = reply.get("nextPageToken")
    return {"nextPageToken": token} if token and not reply.get("isLast") else None


def next_offset(reply: dict, count: int) -> dict | None:
    """Jira lists that give a total."""
    total = reply.get("total")
    return {"startAt": count} if isinstance(total, int) and total > count else None
