"""bailey._auth — credentials from the environment, for every adapter.

Three ways to authenticate, chosen by which variables are set
(PREFIX is BAILEY_CONFLUENCE_ or BAILEY_JIRA_):

1. Site token (unchanged):            PREFIX URL + TOKEN [+ EMAIL]
   Cloud API token (Basic, with EMAIL) or Data Center PAT (Bearer).
2. Scoped service-account token:      PREFIX CLOUD_ID + TOKEN [+ EMAIL]
   Sent to the api.atlassian.com gateway, as Bearer, or as Basic with the
   service account's email.
3. Service-account OAuth 2.0 (2LO):   PREFIX CLOUD_ID + CLIENT_ID + CLIENT_SECRET
   bailey exchanges the client credentials for a 60-minute access token,
   keeps it in memory only, and calls the gateway with it as Bearer.

Per Atlassian's service-account docs: tokens and OAuth credentials of
service accounts must use https://api.atlassian.com/ex/{product}/{cloudId},
not the site URL, and the token request is a form-encoded client_credentials
POST to https://auth.atlassian.com/oauth/token.

Nothing here writes to disk, prompts, or prints a credential.
"""
from __future__ import annotations

import math
import os
import re
import time
import urllib.parse

from . import _http
from ._http import ApiError, AuthError

GATEWAY = "https://api.atlassian.com"
TOKEN_URL = "https://auth.atlassian.com/oauth/token"
EXPIRY_MARGIN = 60.0     # refresh this many seconds before the token expires
_UNKNOWN_EXPIRY = 300.0  # an expiry the server did not state is treated as short
_MAX_EXPIRY = 3600.0     # documented lifetime; never trust a longer one

# The cloud id goes into the gateway URL path, so it must be exactly a UUID.
_CLOUD_ID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.ASCII | re.IGNORECASE)
# An access token goes into a header: visible ASCII only, no spaces or CR/LF.
_TOKEN_CHARS = re.compile(r"[\x21-\x7e]+", re.ASCII)

_GATEWAY_PATHS = {
    "confluence": "/ex/confluence/{cloud}/wiki",
    "jira": "/ex/jira/{cloud}",
}


def is_cloud(base_url: str) -> bool:
    host = (urllib.parse.urlsplit(base_url).hostname or "").lower()
    return host.endswith(".atlassian.net") or host == "api.atlassian.com"


def _is_web_url(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
        # A request line carries ASCII only. A host name may be international.
        return (parts.scheme in ("http", "https") and bool(parts.hostname)
                and parts.path.isascii())
    except ValueError:      # for example an unclosed IPv6 bracket
        return False


def gateway_base(product: str, cloud_id: str) -> str:
    """The api.atlassian.com base URL that replaces the site URL."""
    return GATEWAY + _GATEWAY_PATHS[product].format(cloud=cloud_id.lower())


class ClientCredentials:
    """Mints and caches an access token for a service account (OAuth 2LO).

    The token lives only in this object, for the life of the process. There
    is no refresh token in this flow: a new token is requested with the
    client credentials when the old one is near expiry or is rejected.
    """

    def __init__(self, client_id: str, client_secret: str, *,
                 token_url: str = TOKEN_URL, clock=time.monotonic):
        self._client_id = client_id
        self._client_secret = client_secret
        self._token_url = token_url
        self._clock = clock
        self._token: str | None = None
        self._expires = 0.0

    def __repr__(self) -> str:
        return f"ClientCredentials(client_id={self._client_id!r}, client_secret=***)"

    def token(self) -> str:
        if self._token is None or self._clock() >= self._expires:
            self._mint()
        assert self._token is not None
        return self._token

    def invalidate(self) -> None:
        self._token = None

    def _mint(self) -> None:
        try:
            reply = _http.request(
                "POST", self._token_url,
                form_body={"grant_type": "client_credentials",
                           "client_id": self._client_id,
                           "client_secret": self._client_secret},
                max_retries=1, deadline=60)
        except AuthError as e:
            raise AuthError(f"service-account OAuth: token request refused ({e}); "
                            "check CLIENT_ID and CLIENT_SECRET") from None
        except ApiError as e:
            if e.status == 400:  # invalid_client / unsupported grant
                raise AuthError(f"service-account OAuth: token request rejected "
                                f"({e}); check CLIENT_ID and CLIENT_SECRET") from None
            raise
        token = reply.get("access_token") if isinstance(reply, dict) else None
        if not isinstance(token, str) or not _TOKEN_CHARS.fullmatch(token):
            raise AuthError("service-account OAuth: the token endpoint returned "
                            "no usable access_token")
        self._token = token
        self._expires = self._clock() + _lifetime(reply.get("expires_in")) - EXPIRY_MARGIN


def _lifetime(expires_in) -> float:
    try:
        seconds = float(expires_in)
    except (TypeError, ValueError):
        return _UNKNOWN_EXPIRY
    if not math.isfinite(seconds) or seconds <= 0:
        return _UNKNOWN_EXPIRY
    return min(seconds, _MAX_EXPIRY)


def read_only() -> bool:
    """BAILEY_READ_ONLY: on for any value but an explicit no, so a typo is safe."""
    value = os.environ.get("BAILEY_READ_ONLY", "").strip().lower()
    return value not in ("", "0", "false", "no", "off")


def send(method: str, url: str, static: dict, oauth: ClientCredentials | None, *,
         is_read: bool = False, **kw):
    """One request with the adapter's credentials.

    Every API call goes through here, so this is where BAILEY_READ_ONLY is
    enforced: only GET and HEAD pass, or a POST that its adapter declares to be
    a read (`is_read`, for a search). A new command is refused until it does.

    With OAuth, a 401 means the token expired or was revoked early: mint a
    new one and retry once. A 401 is sent before the request is processed,
    so the retry is safe for writes too. A 403 (missing scope or permission)
    is not retried: a new token has the same scopes.
    """
    if method not in ("GET", "HEAD") and not is_read and read_only():
        raise AuthError("refused: BAILEY_READ_ONLY is set, so bailey does not "
                        "write; nothing was changed")
    if oauth is None:
        return _http.request(method, url, **static, **kw)
    try:
        return _http.request(method, url, bearer=oauth.token(), **kw)
    except AuthError as e:
        if e.status != 401:
            raise
        oauth.invalidate()
        return _http.request(method, url, bearer=oauth.token(), **kw)


def from_env(env, service: str, product: str):
    """Read PREFIX* variables; return (base_url, static_auth, oauth).

    Fails closed (AuthError, exit 3) on a missing or ambiguous configuration,
    before any request is made.
    """
    prefix = f"BAILEY_{service}_"

    def get(name: str) -> str:
        value = env.get(prefix + name, "").strip()
        if not _http.is_text(value):
            raise AuthError(f"{prefix}{name} is not valid UTF-8 text; set it again")
        return value

    url, token, email = get("URL"), get("TOKEN"), get("EMAIL")
    cloud, client_id, client_secret = get("CLOUD_ID"), get("CLIENT_ID"), get("CLIENT_SECRET")

    if cloud and not _CLOUD_ID.fullmatch(cloud):
        raise AuthError(f"{prefix}CLOUD_ID must be the site's cloud ID (a UUID, "
                        "from admin.atlassian.com/s/<cloud id>/...)")

    if client_id or client_secret:
        if not (client_id and client_secret):
            raise AuthError(f"set both {prefix}CLIENT_ID and {prefix}CLIENT_SECRET")
        if token:
            raise AuthError(f"ambiguous auth: {prefix}CLIENT_ID and {prefix}TOKEN "
                            "are both set; unset one")
        if not cloud:
            raise AuthError(f"{prefix}CLOUD_ID is required with CLIENT_ID: "
                            "service-account calls go through api.atlassian.com")
        return (gateway_base(product, cloud), {"bearer": None, "basic": None},
                ClientCredentials(client_id, client_secret))

    if cloud:
        base = gateway_base(product, cloud)   # scoped service-account token
    elif url:
        if not _is_web_url(url):
            raise AuthError(f"{prefix}URL must be a full address such as "
                            "https://your-site.atlassian.net, with any special "
                            "character in the path %-encoded")
        if is_cloud(url) and url.lower().startswith("http:"):
            raise AuthError(f"{prefix}URL must start with https:// for Atlassian "
                            "Cloud: http:// would send the token unencrypted")
        base = url                            # site token (Cloud or DC)
    else:
        raise AuthError(f"{prefix}URL is not set (or {prefix}CLOUD_ID for "
                        "service accounts)")
    if not token:
        raise AuthError(f"{prefix}TOKEN is not set")
    if email:
        return base, {"bearer": None, "basic": (email, token)}, None
    if not _TOKEN_CHARS.fullmatch(token):
        # http.client would reject the header with an error that quotes the token.
        raise AuthError(f"{prefix}TOKEN has a space, line break or non-ASCII "
                        "character in it; copy the token again")
    return base, {"bearer": token, "basic": None}, None
