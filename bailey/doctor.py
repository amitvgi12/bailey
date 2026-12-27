"""bailey doctor — is bailey set up, can it log in, and what may it read?

Read-only, and it never prints the value of a setting (an error that quotes one
shows its name instead), or any page or issue content. A successful read is not proof of a login: Confluence and Jira both
answer 200 to anonymous visitors. So on a site URL the login is checked first,
by asking who bailey is. The api.atlassian.com gateway rejects a bad token by
itself, and a scoped token may lack the scope for that question.
"""
from __future__ import annotations

import contextlib
import difflib
import os
import re
import urllib.parse

from . import __version__, _auth
from ._http import ApiError, AuthError, BridgeError
from .confluence import Confluence
from .jira import Jira

_PRODUCTS = {"confluence": Confluence, "jira": Jira}
_KNOWN = {"BAILEY_READ_ONLY", "BAILEY_CA_BUNDLE"} | {
    f"BAILEY_{product.upper()}_{name}" for product in _PRODUCTS
    for name in ("URL", "TOKEN", "EMAIL", "CLOUD_ID", "CLIENT_ID", "CLIENT_SECRET")}
# Fail fast: a self-check should not sit through the full retry budget.
_LIMITS = {"timeout": 15, "max_retries": 1, "deadline": 45}


def run() -> tuple[dict, int]:
    """Return (report, exit code). The code is that of the first failure."""
    problems = _unknown_settings()
    report: dict = {"ok": False, "version": __version__,
                    "read_only": _auth.read_only(), "problems": problems}
    codes = [AuthError.exit_code] * len(problems)
    configured = False
    for product, adapter in _PRODUCTS.items():
        prefix = f"BAILEY_{product.upper()}_"
        names = sorted(n for n in _KNOWN
                       if n.startswith(prefix) and os.environ.get(n, "").strip())
        if not names:
            report[product] = {"configured": False}
            continue
        configured = True
        report[product], failed = _check_product(product, adapter, names)
        codes += failed
    if not configured:
        problems.append("no BAILEY_CONFLUENCE_* or BAILEY_JIRA_* variables are set")
        codes.append(AuthError.exit_code)
    report["ok"] = not codes
    return report, (codes[0] if codes else 0)


def _unknown_settings() -> list[str]:
    """Names that look like bailey's but do nothing, such as BAILEY_READONLY."""
    problems = []
    for name in sorted(set(os.environ) - _KNOWN):
        ours = name.upper().startswith("BAILEY_")
        close = difflib.get_close_matches(name.upper(), sorted(_KNOWN), n=1,
                                          cutoff=0.6 if ours else 0.92)
        if ours or close:
            hint = f"; did you mean {close[0]}?" if close else ""
            problems.append(f"{name} is not a bailey setting and does nothing{hint}")
    return problems


def _mask(text: str, names: list[str]) -> str:
    """Replace the value of each setting, or the host of a URL, by its name."""
    shown = {}
    for name in names:
        value = os.environ.get(name, "").strip()
        shown[value.lower()] = name
        if name.endswith("_URL"):
            with contextlib.suppress(ValueError):
                shown[(urllib.parse.urlsplit(value).hostname or "").lower()] = name
    shown.pop("", None)
    if not shown:
        return text
    longest_first = sorted(shown, key=len, reverse=True)
    return re.sub("|".join(map(re.escape, longest_first)),
                  lambda m: f"<{shown.get(m[0].lower(), 'hidden')}>", text, flags=re.I)


def _check_product(product: str, adapter, names: list[str]) -> tuple[dict, list[int]]:
    result: dict = {"configured": True, "settings": names}
    checks: list[dict] = []
    codes: list[int] = []

    def check(name: str, call, scope: str = "") -> BridgeError | None:
        try:
            note = call()
        except BridgeError as e:
            detail = _mask(str(e), [*names, "BAILEY_CA_BUNDLE"])
            if scope and isinstance(e, AuthError):
                detail += f"; this needs the {scope} scope"
            checks.append({"name": name, "ok": False, "detail": detail})
            codes.append(e.exit_code)
            return e
        checks.append({"name": name, "ok": True, **({"detail": note} if note else {})})
        return None

    client = None

    def connect():
        nonlocal client
        client = adapter.from_env()

    if check("settings", connect) is None:
        checks.pop()    # only worth reporting when it fails
        gateway = client.base.startswith(_auth.GATEWAY)
        result["type"] = ("cloud gateway" if gateway else
                          "cloud" if _auth.is_cloud(client.base) else "self-hosted")
        result["auth"] = ("oauth" if client._oauth else
                          "basic" if client._auth["basic"] else "bearer")
        login, reads = (_confluence if product == "confluence" else _jira)(client)
        if gateway or check("login", login) is None:
            for name, call, scope in reads:
                error = check(name, call, scope if gateway else "")
                if error is not None and not error.status:
                    break   # no usable answer, so the next one would fail too
            else:
                checks.append({"name": "write", "ok": None, "detail": (
                    "refused, because BAILEY_READ_ONLY is set" if _auth.read_only()
                    else "not tested: bailey doctor never writes")})
    result["checks"] = checks
    return result, codes


def _expect(reply, key: str) -> str | None:
    items = reply.get(key) if isinstance(reply, dict) else None
    if not isinstance(items, list):
        raise ApiError(0, "unexpected reply: this does not look like the Atlassian API")
    return None if items else "it worked, but nothing is visible to this account"


def _confluence(client: Confluence):
    def login():
        me = client._req("GET", "/user/current", **_LIMITS)
        if not isinstance(me, dict) or me.get("type") in (None, "anonymous"):
            raise AuthError("the site sees an anonymous visitor, so the login did "
                            "not work: check the token and email")

    def read(path_v1: str, path_v2: str):
        send, path = ((client._req_v2, path_v2) if client.cloud
                      else (client._req, path_v1))
        return _expect(send("GET", path, params={"limit": 1}, **_LIMITS), "results")

    def search():
        return _expect(client._req("GET", "/content/search", params={
            "cql": "type = page", "limit": 1}, **_LIMITS), "results")

    return login, [
        ("read spaces", lambda: read("/space", "/spaces"), "read:space:confluence"),
        ("read pages", lambda: read("/content", "/pages"), "read:page:confluence"),
        ("search", search, "search:confluence")]


def _jira(client: Jira):
    def login():
        client._req("GET", "/myself", **_LIMITS)

    def search():
        # Jira Cloud refuses a query with no search restriction.
        return _expect(client._req("GET", client.search_path, params={
            "jql": "created >= -3650d", "maxResults": 1, "fields": "id"},
            **_LIMITS), "issues")

    return login, [("read and search issues", search, "read:jira-work")]
