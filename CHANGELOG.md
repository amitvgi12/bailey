# Changelog

## Unreleased

**Scoped tokens and service accounts need new scopes for page comments:**
`read:comment:confluence` and `write:comment:confluence`. Nothing else needs a change.

- `confluence comments` reads the comments on a page or blog post: page comments and
  inline ones, with their replies. `confluence comment` adds a comment to a page.
- `jira comments`, `jira create-issue`, `jira transitions` and `jira transition` are
  new. `transition` takes a status or a transition's name or id, changes nothing when
  that is ambiguous, and reads the new status back.
- `--limit` now returns that many results. `confluence search` and `jira search` used to
  return one page of them, and nothing said that there were more. A list that stops at
  the limit now says so in `warnings`. `confluence spaces` has `--limit` too. A limit
  below 1 exits `2`.
- `get-page --text` keeps what changes the meaning of a page. Struck-out text, table
  columns, merged cells, dates, links, mentions, task states, list numbers and macro
  titles used to be dropped or run together. Images and macros that text cannot show
  are named in place and in `warnings`, and so is an archived page.
- `get-page --text` replies have a new field, `status`. A reply without a page body is
  now an error, not an empty page.
- When Jira refuses a write, the error now names the field that is wrong.
- Output into a command that stops reading early, such as `| head`, no longer ends with
  a traceback and exit `1` after a write that succeeded. If the output cannot be
  written, for example to a full disk, the error says that the command had finished.
- An empty `--body` now exits `2`, and nothing is sent.
- An argument that is not valid UTF-8 now exits `2`, and nothing is sent. A title,
  message or comment used to be saved with a broken character and exit `0`, and
  `confluence search` gave a traceback.
- A `BAILEY_*` setting that is not valid UTF-8, or a URL with an unescaped special
  character in its path, now exits `3` with a clear message instead of a traceback.

## 0.4.1 — 2026-12-27

- A `--file` that is missing, unreadable, a directory or not UTF-8 now exits `2`
  with the usual JSON error, instead of a traceback. Nothing is sent.
- `--file -` always reads stdin as UTF-8, like a file. It used to follow the
  locale, which could save garbled text (`Ã©` for `é`) and exit `0`.
- `update-page --file ""` (often an unset shell variable) now exits `2`. It used to
  save the old text as a new version and exit `0`.
- An empty body, from a file or from stdin, now exits `2`. It used to blank the page
  and exit `0`, for example when the command before the pipe failed. To blank a page
  on purpose, send `<p></p>`.
- `get-page --text` now includes code blocks, with their indentation, and link text.
  They were dropped without a warning.
- Output is always UTF-8. It used to follow the locale, so a character outside it (on
  Windows, often anything beyond Western European letters) crashed bailey with exit
  `1` after a write that had succeeded. **On Windows, read the output as UTF-8.**
- The 300-second deadline now covers the whole exchange. A server that sent its
  headers or chunk sizes slowly could still hang bailey, although 0.2.0 said it could
  not. A write that hits the deadline now says that it may have happened.
- A reply that is nested too deeply or holds a very long number, and an error reply
  that breaks off, now give the usual JSON error instead of a traceback.
- A `BAILEY_CA_BUNDLE` that is not a PEM certificate file now exits `3` with a clear
  message instead of a traceback.
- `bailey doctor` shows a setting's name where an error would quote its value, such as
  the CA bundle path or the host name.

## 0.4.0 — 2026-12-27

- `BAILEY_READ_ONLY=1` makes bailey refuse every write (`create-page`,
  `update-page`, `comment`) with exit `3`. Reads and `--dry-run` still work.
- `bailey doctor` checks your settings, login and read access for each product. It
  only reads, and never prints the value of a setting. It also reports settings
  that do nothing, such as `BAILEY_READONLY`.
- A `BAILEY_*_URL` that is not a full `https://` or `http://` address exits `3`
  with a clear message, instead of a traceback.

## 0.3.0 — 2026-12-27

On Confluence Cloud, `get-page`, `create-page`, `update-page` and `spaces` now use
REST v2, because Atlassian is removing the v1 endpoints (`HTTP 410`).
`search` stays on v1, which Atlassian still supports. Data Center is unchanged.

**Scoped tokens and service accounts need new scopes:** `read:page:confluence`,
`write:page:confluence` and `read:space:confluence`. Unscoped API tokens need no
change.

Replies keep the v1 field names. What differs on Cloud:

- `version.by` holds only an `accountId`. v2 does not return the author's name.
- `get-page` makes a second request for the space key. If the token may not read
  spaces, the page is still returned, with a `warnings` list.
- `get-page` also reads blog posts, as before. `update-page` changes pages only.
- `update-page` refuses a page that is not published. v2 would restore a trashed
  page and drop the new text.
- `update-page --minor` still saves, and says in `warnings` that v2 has no
  minor-edit field.
- `create-page` without `--parent-id` puts the page under the space homepage.
- The `--dry-run` payloads show the v2 request, and `create-page --dry-run` makes
  one read request to look up the space.

Fixes, on Data Center too:

- A title-only `update-page` stops if the server did not return the page body,
  instead of blanking the page.

## 0.2.0 — 2026-12-27

**Upgrade from 0.1.0.** 0.1.0 can send your Atlassian token to another host, or
over plain HTTP, when the server answers with a redirect (details below).

**Known problem:** on Confluence Cloud, expect `get-page`, `create-page`,
`update-page` and `spaces` to fail with `HTTP 410`, in 0.1.0 as well, because
Atlassian is removing the v1 endpoints they call. The next release moves them to
the v2 API. `search`, Jira and Data Center are not affected.

Commands:

- `jira search` uses `/rest/api/2/search/jql` on Cloud, because Atlassian is
  removing `/rest/api/2/search` (CHANGE-2046). Cloud replies now carry `isLast`
  and `nextPageToken` instead of `total`, and Cloud rejects a JQL query with no
  search restriction. Data Center is unchanged.
- `create-page` has `--dry-run`. The README promised it on every mutating
  command, but `create-page` lacked it.
- `scripts/live_check.py` checks bailey against a real site, read-only by default.

Atlassian Cloud service accounts, through the `api.atlassian.com` gateway:

- OAuth 2.0 client credentials: set `BAILEY_<SVC>_CLOUD_ID`, `_CLIENT_ID` and
  `_CLIENT_SECRET`. bailey requests a 60-minute access token from
  `auth.atlassian.com`, keeps it in memory only, and requests a new one on
  expiry or a `401` (one retry; a `403` scope error is not retried).
- Scoped service-account API tokens: set `_CLOUD_ID` with `_TOKEN` (Bearer), plus
  `_EMAIL` for Basic.
- Partial or ambiguous settings, and a cloud ID that is not a UUID, fail with
  exit `3` before any request.

Security fixes from the 2026-12-10 audit:

- Redirects no longer carry credentials off the configured origin. urllib's
  default handler forwarded `Authorization` to any host a `Location` named,
  including https→http. Cross-origin redirects, and any redirect of a write,
  are now refused.
- A `2xx` reply that is not JSON (for example an SSO login page) is an error,
  and writes (`create-page`, `update-page`, `comment`) must return an `id`, so a
  write that never happened can no longer exit `0`.
- Response bodies are capped at 32 MiB, and each request has one 300-second
  deadline across reads, retries and backoff. A slow-drip server can no longer
  hang the CLI. Socket timeouts and truncated bodies now map to exit `1` with
  JSON on stderr instead of an uncaught exception. A network error during a
  write is never retried (the server may have applied it); the error says to
  read the target back first.
- Page ids and Jira issue keys are validated before they go into URL paths;
  a malformed one exits `2` (new `UsageError`) without making a request.
- Writes are retried only on `429` and `503`; a `502`/`504` can arrive after
  the server applied the write, so retrying could duplicate a page or comment.
- A bearer token with a space, line break or non-ASCII character in it exits `3`.
  0.1.0 crashed with a traceback that printed the token.
- An `http://` URL for an Atlassian Cloud site exits `3` before any request;
  0.1.0 sent the token unencrypted. Self-hosted `http://` URLs still work.
- A `Retry-After` of NaN, infinity, a negative number or an HTTP-date falls
  back to exponential backoff instead of crashing in `time.sleep`.
- Release pipeline: every action pinned to a commit SHA (Dependabot keeps them
  current), `contents: read` token by default, `persist-credentials: false`, and
  build tools installed from a hash-locked file with `--no-isolation`.
- Packaging: SPDX `license = "MIT"` (setuptools ≥ 77); the license-table form
  stops building after 2027-02-18.

## 0.1.0 — 2026-07-05

Initial release.

- `BAILEY_CA_BUNDLE` for self-hosted instances behind corporate CAs (verification always on; no insecure mode by design).

- Zero-dependency core HTTP layer: retries with backoff, Retry-After support,
  typed errors mapped to stable exit codes (0/1/3/4/5).
- Confluence adapter (Cloud + Data Center): get-page (JSON or plain text),
  CQL search, list spaces, create-page, update-page with optimistic
  concurrency (`--expect-version`) and `--dry-run`.
- Jira adapter (minimal): get-issue, JQL search, comment with `--dry-run`.
- Bundled Claude Agent Skill (`skills/bailey-confluence`) with the write
  safety ritual and untrusted-content rules.
- 15-test unit suite; CI across Python 3.9–3.13.
