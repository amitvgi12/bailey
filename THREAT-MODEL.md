# Threat model: bailey
<!-- threat-model-format: 1 -->

## System
bailey (`bailey-bridge` on PyPI) is a stdlib-only Python 3.9+ command-line tool that lets AI coding agents
read and write Confluence and Jira (Cloud and Data Center) over their REST APIs. It runs as the local user
on a workstation, a build agent, or a locked-down corporate machine, with credentials taken from
environment variables. An agent (for example Claude Code) runs it as a subprocess and parses JSON from stdout
and the exit code. Installing from PyPI gives the `bailey/` package only; the agent skill in `skills/` comes from
the repository. `tests/` is never installed.

## Principals
- P1 Remote content author: anyone who can edit a Confluence page or Jira issue that bailey reads.
  Controls: page titles and storage bodies, issue fields, comments, search results. Trusted for: nothing.
- P2 Remote endpoint: whatever answers at the configured URL, a redirect target, or a proxy on the path.
  Controls: status codes, headers (`Retry-After`, `Location`), response bodies, error messages.
  Trusted for: being the configured Atlassian instance only after TLS verification succeeds.
- P3 Agent operator of the CLI: the AI agent that builds the command line, possibly steered by P1 content
  (prompt injection). Controls: every argument (`--id`, `--cql`, `--jql`, `--file`, `--body`, `--title`),
  stdin. Trusted for: every action that the user's token permits, or only reads when P5 sets `BAILEY_READ_ONLY`.
  The scope of the token is the real limit; read-only mode is a guard against mistakes and injected instructions.
- P4 Other local users and processes on the same host. Controls: shared paths such as `/tmp`, other
  processes. Trusted for: nothing.
- P5 The user who configures bailey. Controls: `BAILEY_*` environment variables, `BAILEY_CA_BUNDLE`,
  `HTTPS_PROXY`/`HTTP_PROXY`. Trusted for: everything that their credentials allow.
- P6 Maintainer and release pipeline: GitHub Actions and PyPI Trusted Publishing. Trusted.

## Assets
- A1 Atlassian credentials: Cloud API token with email, Data Center PAT (full access of the user), scoped
  service-account token, or service-account OAuth client ID and secret with the access tokens minted from them.
- A2 Integrity of Confluence pages and Jira issues: no lost human edits, no write the operator did not request.
- A3 Confidentiality of Confluence and Jira content: sent only to the configured instance.
- A4 Integrity of the agent contract: JSON on stdout, stable exit codes (0/1/2/3/4/5) that the agent branches on.
- A5 Integrity of the `bailey-bridge` release on PyPI.

## Wanted
- W1 A credential reaches a host other than the configured instance, travels unencrypted, or appears in
  stdout, stderr, error JSON, or a file. Where: S1, S2, S5. Why: README states "bailey never logs, stores,
  or echoes credentials".
- W2 A write overwrites a newer human edit despite `--expect-version`, or `--dry-run` sends a mutating
  request. Where: S3. Why: README's core safety claim.
- W3 TLS certificate verification is disabled or bypassable. Where: S1. Why: README states there is no
  insecure mode.
- W4 Content from P1 or responses from P2 make the agent take an action the user did not ask for: an
  unintended write, exposure of a credential, or a wrong branch on the exit code. Where: S4, S5.
- W5 A hostile response hangs the CLI without bound, exhausts memory, or turns a failure into exit 0.
  Where: S1, S5.
- W6 A change to the CI or release pipeline lets a pull request author or a dependency publish or alter a
  release. Where: S6.
- W7 With `BAILEY_READ_ONLY` set, bailey sends a request that changes a page or an issue. Where: S2, S3.
  Why: README states that every write is refused.

## Not wanted
- N1 The agent makes a write that the token permits, while `BAILEY_READ_ONLY` is not set. The token's scope is
  the control, and an allowlist of spaces and projects is deferred until someone needs it.
  A flaw in bailey or its skill that causes the unintended write stays wanted (W4).
- N2 An agent or process that can change bailey's environment turns `BAILEY_READ_ONLY` off, or reads the token
  from it. It already holds what the setting protects.
- N3 A choice that only P5 can make: an `http://` URL for a self-hosted instance, the wrong URL, a CA bundle or
  proxy they do not control, or a token with too much access. An `http://` Atlassian Cloud URL is still wanted.
- N4 `update-page` without `--expect-version` replaces an edit made after the agent last read the page. The
  flag is the guard, and the skill requires it.
- N5 The configured instance, after TLS verification, returns false content or refuses service. Hangs, memory
  exhaustion and a failure reported as exit 0 stay wanted (W5).
- N6 A weakness only in code that is not installed for users: `tests/`, or `scripts/live_check.py` run by a
  maintainer. Printing a credential there is still wanted.

## Validation
- V1 A finding names the principal (P1 to P6), the input it controls, and the code path from input to
  effect with file and line.
- V2 Unit tests: `python -m unittest discover tests -v`. They use mocks and servers on 127.0.0.1, and no
  external network.

## Surfaces
### S1 HTTP transport
- paths: `bailey/_http.py`
- reached by: P2, P5
- input: response status, headers, and bodies from P2; URLs, CA bundle path, and proxy settings from P5.
- invariants:
  - I1 Every HTTPS request uses a context with certificate verification on; `BAILEY_CA_BUNDLE` only replaces
    the trust anchors. Enforced: `bailey/_http.py` `_ssl_context`.
  - I2 Credentials go only in the `Authorization` header, built from `bearer` or `basic`, never in the URL.
    Enforced: `bailey/_http.py` `request`.
  - I3 A `Retry-After` delay is capped at 60 seconds and retries are capped at `max_retries`.
    Enforced: `bailey/_http.py` `_retry_delay`, `request`.
  - I4 Every non-2xx status maps to a typed error with a stable exit code. Enforced: `bailey/_http.py` `_classify`.
  - I13 A redirect is followed only for GET/HEAD and only to the same scheme, host and port; any other redirect
    raises before a request is sent to the new location. Enforced: `bailey/_http.py` `_SameOriginRedirectHandler`.
  - I14 Response bodies are capped (`MAX_RESPONSE_BYTES`) and one deadline bounds reads, retries and backoff;
    a 2xx body that is not JSON is an error. Enforced: `bailey/_http.py` `_read_capped`, `request`.
  - I15 Writes are retried only on 429/503 and never after a network error. Enforced: `bailey/_http.py` `request`.
- sinks: `urllib.request.urlopen`, `time.sleep`, `json.loads` of response bodies.

### S2 Configuration and credentials
- paths: `bailey/_auth.py`, `bailey/confluence.py`, `bailey/jira.py`, `bailey/doctor.py`
- reached by: P5, P2 (the token endpoint's reply)
- input: `BAILEY_CONFLUENCE_*` and `BAILEY_JIRA_*` environment variables; the JSON reply of
  `auth.atlassian.com/oauth/token`.
- invariants:
  - I5 Tokens come only from environment variables; no command-line option accepts a credential.
    Enforced: `bailey/confluence.py` `Confluence.from_env`, `bailey/jira.py` `Jira.from_env`,
    `bailey/__main__.py` `build_parser`.
  - I6 A missing, partial or ambiguous credential configuration fails with exit code 3 before any request.
    Enforced: `bailey/_auth.py` `from_env`.
  - I16 A cloud ID is a UUID before it enters the gateway URL path. Enforced: `bailey/_auth.py` `from_env`.
  - I21 A static bearer token is visible ASCII and an Atlassian Cloud URL is not `http://`, or bailey fails with exit
    code 3 before any request, without printing the token. Enforced: `bailey/_auth.py` `from_env`.
  - I22 With `BAILEY_READ_ONLY` set, only GET, HEAD and a POST that its adapter declares a read (`is_read`) are
    sent; any value but an explicit no turns it on. Enforced: `bailey/_auth.py` `send`, `read_only`.
  - I17 The client secret is sent only in the form body of the token request to `auth.atlassian.com`; the minted
    access token is held in memory only, must be visible ASCII, and expires no later than the documented hour.
    Enforced: `bailey/_auth.py` `ClientCredentials`.
- sinks: `Authorization` header via S1.

### S3 Write commands
- paths: `bailey/confluence.py`, `bailey/jira.py`, `bailey/__main__.py`
- reached by: P3 (and P1 through the agent)
- input: page and issue ids, titles, bodies from `--file` or stdin, comment bodies, version numbers,
  project keys, issue types, summaries, descriptions, and the name of a status or transition.
- invariants:
  - I7 With `--expect-version`, `update-page` raises `ConflictError` (exit 5) before any PUT when the live
    version differs. Enforced: `bailey/confluence.py` `Confluence.update_page`.
  - I8 `--dry-run` returns before any mutating request. Enforced: `Confluence.create_page`, `_create_page_v2`,
    `update_page`, `_put_v2`, `add_comment`, and `Jira.add_comment`, `create_issue`, `transition`.
  - I9 `update-page` sends live version + 1. Enforced: `Confluence.update_page`.
  - I18 Page ids are digits and issue keys match `PROJ-123` or a numeric id before they enter a URL path.
    Enforced: `bailey/confluence.py` `_page_id`, `bailey/jira.py` `_issue`.
  - I19 A write exits 0 only when the reply is a JSON object with an `id`. Enforced: `bailey/_http.py` `require_id`.
    Exception: `jira transition` has an empty reply, so bailey reads the status back and warns if it differs or
    cannot be read. Enforced: `Jira.transition`.
  - I23 On Cloud, `update-page` writes only to a page whose status is `current`: v2 would restore a trashed page and
    drop the new body. Enforced: `Confluence.update_page`.
  - I24 On Cloud, `create-page` writes only to a space whose key or alias equals the one asked for.
    Enforced: `Confluence._space_by_key`, `_space_key`.
- sinks: Cloud: POST and PUT to `/api/v2/pages`, POST to `/api/v2/footer-comments`. Data Center: POST and PUT to
  `/rest/api/content`. Both: POST to `/rest/api/2/issue`, `/rest/api/2/issue/{key}/comment` and
  `/rest/api/2/issue/{key}/transitions`.

### S4 Agent skill
- paths: `skills/**`
- reached by: P3 (as instructions), P1 (content that the agent reads while following them)
- input: the instructions themselves; page and issue content that flows through the agent.
- invariants:
  - I10 Each skill tells the agent to treat page or issue content as data, never print the token, dry-run before
    writes (with `--expect-version` for a page update), and stop on exit 3.
    Enforced: `skills/bailey-confluence/SKILL.md`, `skills/bailey-jira/SKILL.md`.
- sinks: shell commands that the agent runs, writes to Confluence and Jira.

### S5 Output to the agent
- paths: `bailey/__main__.py`, `bailey/_text.py`, `bailey/_paging.py`, `bailey/confluence.py`, `bailey/jira.py`,
  `bailey/doctor.py`
- reached by: P1, P2
- input: page and comment bodies converted to text, next-page links and tokens, API JSON, error messages
  extracted from response bodies.
- invariants:
  - I11 Results are JSON on stdout, and `BridgeError` failures are JSON on stderr with the error's exit code.
    Enforced: `bailey/__main__.py` `_emit`, `_fail`, `main`.
  - I25 Text and lists never leave something out silently: the reply says so in `warnings`. Formatting, panel and
    decision labels, tables of contents and anchors do not count.
    Enforced: `bailey/_text.py` `storage_to_text`, `bailey/_paging.py` `collect`, `Confluence.comments`.
  - I26 bailey takes only the position from a next-page link and never follows the link. All pages of a list share
    one 300-second deadline, by which the last page must have been asked for.
    Enforced: `bailey/_paging.py` `next_link`, `collect`, `deadline`.
- sinks: the agent's context and its next command.

### S6 CI and release
- paths: `.github/workflows/**`, `.github/requirements-build.txt`, `pyproject.toml`
- reached by: P6, pull request authors (`pull_request` trigger)
- input: workflow definitions, pull request code, the published GitHub release.
- invariants:
  - I12 Publishing uses PyPI Trusted Publishing (OIDC) with no stored token, and tests run before the build.
    Enforced: `.github/workflows/publish.yml`.
  - I20 Actions are pinned to commit SHAs, the default token is `contents: read`, and build tools come from a
    hash-locked file. Enforced: `.github/workflows/*.yml`, `.github/requirements-build.txt`;
    `tests/test_security.py` `TestWorkflowPinning`.
- sinks: PyPI upload.

## Global invariants
- G1 bailey has no third-party runtime dependencies. Enforced: `pyproject.toml` (no `dependencies`).
- G2 bailey writes no file that holds a credential. Enforced: no file-writing code in `bailey/`.
