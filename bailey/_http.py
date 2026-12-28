"""bailey._http — stdlib-only HTTP with retries, backoff, and typed errors.

Design rules:
- Zero third-party dependencies. urllib is enough.
- Every failure maps to a typed error with a stable shell exit code,
  so AI agents (and shell scripts) can branch on outcomes reliably.
- Retries only on transient statuses, with exponential backoff and
  respect for Retry-After.
- Credentials never leave the configured origin: redirects to another
  scheme, host or port are refused, and so is any redirect of a write.
- Remote bytes are bounded: a size cap on every body and one overall
  deadline from the DNS lookup to the last byte, retries and backoff included.
"""
from __future__ import annotations

import base64
import http.client
import json
import math
import os
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import __version__

USER_AGENT = f"bailey/{__version__} (zero-dependency agent bridge)"
RETRY_STATUSES = {429, 502, 503, 504}
# A 502/504 can arrive after the origin applied a write, so writes are retried
# only when the server said it did not take the request.
WRITE_RETRY_STATUSES = {429, 503}
_READ_METHODS = ("GET", "HEAD")
MAX_RESPONSE_BYTES = 32 * 1024 * 1024   # a large Confluence page is a few MiB
MAX_ERROR_BODY_BYTES = 64 * 1024        # error bodies are only mined for a message
DEFAULT_DEADLINE = 300.0                # seconds, for one request incl. retries
_CHUNK = 64 * 1024
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _ssl_context() -> ssl.SSLContext:
    """System trust store by default; BAILEY_CA_BUNDLE adds a corporate CA.

    Self-hosted Confluence/Jira commonly sits behind an internal CA. Point
    BAILEY_CA_BUNDLE at the PEM file and verification keeps working —
    bailey never offers an 'ignore certificates' switch on purpose.
    """
    cafile = os.environ.get("BAILEY_CA_BUNDLE", "").strip()
    if cafile:
        if not os.path.isfile(cafile):
            raise AuthError(f"BAILEY_CA_BUNDLE points to a missing file: {cafile}")
        try:
            return ssl.create_default_context(cafile=cafile)
        except OSError as e:    # ssl.SSLError is one too
            raise AuthError("BAILEY_CA_BUNDLE is not a readable PEM certificate "
                            f"file: {e.strerror or e}") from None
    return ssl.create_default_context()


class BridgeError(Exception):
    """Base error. `exit_code` is the shell exit status agents can rely on."""

    exit_code = 1
    status: int | None = None  # HTTP status, when the error came from a response


class UsageError(BridgeError):
    """Bad input, caught before anything is written (e.g. a malformed id)."""

    exit_code = 2


class AuthError(BridgeError):
    """401/403 or missing credentials."""

    exit_code = 3


class NotFoundError(BridgeError):
    """404 — the resource does not exist (or you can't see it)."""

    exit_code = 4


class ConflictError(BridgeError):
    """409 or an optimistic-concurrency version mismatch."""

    exit_code = 5


class ApiError(BridgeError):
    """Any other non-2xx response."""

    def __init__(self, status: int, message: str, body: str = ""):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.body = body


class _DeadlineExceeded(Exception):
    """The overall deadline passed while an attempt was still running."""


def is_text(value: str) -> bool:
    """False for bytes that were not UTF-8, which Python passes as surrogates.

    JSON can carry a surrogate, so it would reach the page as a broken character.
    """
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _classify(status: int, message: str, body: str) -> BridgeError:
    err: BridgeError
    if status in (401, 403):
        err = AuthError(f"HTTP {status}: {message} — check your token/env vars")
    elif status == 404:
        err = NotFoundError(f"HTTP 404: {message}")
    elif status == 409:
        err = ConflictError(f"HTTP 409: {message}")
    else:
        return ApiError(status, message, body)
    err.status = status
    return err


def _origin(url: str) -> tuple[str, str, int | None]:
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    port = parts.port or _DEFAULT_PORTS.get(scheme)  # .port raises on garbage
    return scheme, (parts.hostname or "").lower(), port


def _show(origin: tuple[str, str, int | None]) -> str:
    scheme, host, port = origin
    return f"{scheme}://{host}:{port}"


class _SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only for reads, and only within the same origin.

    urllib's default handler copies every header, Authorization included, to
    whatever host a Location names, even from https to http. An SSO front end
    or a renamed site can therefore receive the user's token. A redirected
    POST also silently turns into a GET, so the write never happens.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        method = req.get_method()
        if method not in ("GET", "HEAD"):
            if fp is not None:
                fp.close()
            raise ApiError(code, f"refused to follow a redirect of {method}: "
                                 "the write was not made")
        try:
            old, new = _origin(req.full_url), _origin(newurl)
        except ValueError:
            old, new = None, None
        if old is None or old != new:
            if fp is not None:
                fp.close()
            target = _show(new) if new else "an unparseable location"
            raise ApiError(code, f"refused redirect to {target}: credentials "
                                 "are only sent to the configured origin")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(req: urllib.request.Request, timeout: float,
          context: ssl.SSLContext | None):
    handlers: list = [_SameOriginRedirectHandler()]
    if context is not None:
        handlers.append(urllib.request.HTTPSHandler(context=context))
    return urllib.request.build_opener(*handlers).open(req, timeout=timeout)


def _read_capped(resp, limit: int, deadline: float, *,
                 truncate: bool = False) -> bytes:
    """Read a body in chunks, enforcing a size cap and the overall deadline.

    read1 returns as soon as any bytes arrive, so a server that drips one
    byte at a time is still checked against the deadline between chunks.
    """
    read = getattr(resp, "read1", None) or resp.read
    chunks: list[bytes] = []
    total = 0
    while True:
        if time.monotonic() > deadline:
            raise _DeadlineExceeded
        chunk = read(_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            if truncate:
                chunks.append(chunk[: len(chunk) - (total - limit)])
                break
            raise ApiError(0, f"response too large (over {limit} bytes)")
        chunks.append(chunk)
    return b"".join(chunks)


def _exchange(req: urllib.request.Request, timeout: float,
              context: ssl.SSLContext | None, end: float):
    """Send once and read the reply: (ok, status, reason, headers, body)."""
    try:
        with _open(req, timeout, context) as resp:
            body = _read_capped(resp, MAX_RESPONSE_BYTES, end)
            return True, resp.status, "", resp.headers, body
    except urllib.error.HTTPError as e:
        try:
            body = _read_capped(e, MAX_ERROR_BODY_BYTES, end, truncate=True)
        except (OSError, http.client.HTTPException):
            body = b""      # the status is the answer; the body only explains it
        finally:
            e.close()
        return False, e.code, e.reason, e.headers, body


def _within(end: float, call):
    """Return call(), or raise _DeadlineExceeded once `end` has passed.

    A socket timeout restarts with every byte, so a server that drips headers
    or chunk sizes never trips it, and http.client offers no hook in between.
    The call therefore runs in a daemon thread, which is abandoned when late.
    """
    outcome: list = []

    def run():
        try:
            outcome.append((call(), None))
        except BaseException as e:  # handed to the caller, which raises it
            outcome.append((None, e))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(max(0.0, end - time.monotonic()))
    if not outcome:
        raise _DeadlineExceeded
    result, error = outcome[0]
    if error is not None:
        raise error
    return result


def require_id(result, action: str):
    """A write is confirmed only by a JSON object carrying the new id."""
    if isinstance(result, dict) and result.get("id") not in (None, ""):
        return result
    raise ApiError(0, f"{action}: the reply has no id, so the write is not "
                      "confirmed; read the target back before retrying")


def request(
    method: str,
    url: str,
    *,
    bearer: str | None = None,
    basic: tuple[str, str] | None = None,
    params: dict | None = None,
    json_body: dict | None = None,
    form_body: dict | None = None,
    timeout: float = 30,
    max_retries: int = 3,
    deadline: float = DEFAULT_DEADLINE,
):
    """Perform an HTTP request. Returns parsed JSON (dict/list), or {} for an
    empty body.

    `timeout` bounds each socket operation; `deadline` bounds the whole call,
    including retries and backoff. Raises a typed BridgeError on failure,
    including a 2xx whose body is not JSON (an SSO or proxy page, not the API).
    """
    if params:
        sep = "&" if "?" in url else "?"
        url = url + sep + urllib.parse.urlencode(params)

    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    data = None
    if json_body is not None and form_body is not None:
        raise ValueError("pass json_body or form_body, not both")
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif form_body is not None:
        data = urllib.parse.urlencode(form_body).encode("ascii")
        headers["Content-Type"] = "application/x-www-form-urlencoded"

    if bearer:
        headers["Authorization"] = "Bearer " + bearer
    elif basic:
        raw = f"{basic[0]}:{basic[1]}".encode("utf-8")
        headers["Authorization"] = "Basic " + base64.b64encode(raw).decode("ascii")

    context = _ssl_context() if url.lower().startswith("https") else None
    end = time.monotonic() + deadline
    last_error: BridgeError | None = None
    for attempt in range(max_retries + 1):
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise last_error or ApiError(0, "request exceeded the overall deadline")
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            ok, status, reason, reply_headers, raw = _within(end, lambda: _exchange(
                req, max(0.1, min(timeout, remaining)), context, end))
        except _DeadlineExceeded:
            message = "request exceeded the overall deadline"
            if method not in _READ_METHODS:
                message += (f"; the {method} may or may not have happened, "
                            "read the target back before retrying")
            raise ApiError(0, message) from None
        except (OSError, http.client.HTTPException) as e:
            # URLError, socket timeouts, resets and truncated bodies alike.
            reason = getattr(e, "reason", None) or e.__class__.__name__
            if method not in _READ_METHODS:
                # The server may have applied the write before the connection
                # broke; retrying blindly could duplicate a page or comment.
                raise ApiError(0, f"network error during {method}: {reason}; "
                                  "the write may or may not have happened, "
                                  "read the target back before retrying") from None
            error = ApiError(0, f"network error: {reason}")
            delay = float(2**attempt)
            if attempt < max_retries and time.monotonic() + delay <= end:
                time.sleep(delay)
                last_error = error
                continue
            raise error from None
        if ok:
            return _parse(raw, status, reply_headers) if raw else {}
        body = raw.decode("utf-8", errors="replace")
        error = _classify(status, _extract_message(body) or reason
                          or "request failed", body)
        retryable = (WRITE_RETRY_STATUSES if method not in _READ_METHODS
                     else RETRY_STATUSES)
        if status not in retryable or attempt >= max_retries:
            raise error
        delay = _retry_delay(reply_headers.get("Retry-After"), attempt)
        if time.monotonic() + delay > end:
            raise error
        time.sleep(delay)
        last_error = error
    raise last_error or ApiError(0, "request failed after retries")


def _parse(raw: bytes, status: int, headers):
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        ctype = str(headers.get("Content-Type", "unknown"))[:80]
        raise ApiError(status, f"expected JSON but got {ctype}: a login, SSO or "
                               "proxy page may have answered instead of the "
                               "API") from None
    except (ValueError, RecursionError):    # Python's limits on digits and depth
        raise ApiError(status, "the reply is JSON that Python cannot read: nested "
                               "too deeply, or a number with too many digits") from None


def _retry_delay(retry_after: str | None, attempt: int) -> float:
    """Seconds to wait: Retry-After in seconds (capped at 60), else backoff.

    An HTTP-date, NaN, infinity or a negative number falls back to backoff;
    time.sleep would raise on NaN or a negative value.
    """
    if retry_after:
        try:
            value = float(retry_after)
        except ValueError:
            value = math.nan
        if math.isfinite(value) and value >= 0:
            return min(value, 60.0)
    return float(min(2**attempt, 60))


def _extract_message(body: str) -> str:
    """Pull a human-readable message out of a JSON error body, if present."""
    try:
        parsed = json.loads(body)
    except (ValueError, TypeError, RecursionError):
        return ""
    if isinstance(parsed, dict):
        for key in ("message", "errorMessage", "error"):
            value = parsed.get(key)
            if isinstance(value, str) and value:
                return value
        msgs, errors = parsed.get("errorMessages"), parsed.get("errors")
        found = [str(m) for m in msgs] if isinstance(msgs, list) else []
        if isinstance(errors, dict):    # Jira: field -> what is wrong with it
            found += (f"{field}: {text}" for field, text in errors.items()
                      if isinstance(text, str))
        elif isinstance(errors, list):  # Confluence v2
            found += (e[key] for e in errors if isinstance(e, dict)
                      for key in ("title", "detail")
                      if isinstance(e.get(key), str) and e[key])
        return "; ".join(found)
    return ""
