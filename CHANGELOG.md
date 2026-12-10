# Changelog

## Unreleased

Security fixes from the 2026-12-10 audit:

- Redirects no longer carry credentials off the configured origin. urllib's
  default handler forwarded `Authorization` to any host a `Location` named,
  including https→http. Cross-origin redirects, and any redirect of a write,
  are now refused.
- A `2xx` reply that is not JSON (for example an SSO login page) is an error,
  and writes (`create-page`, `update-page`, `comment`) must return an `id`, so a
  write that never happened can no longer exit `0`.
- Response bodies are capped at 32 MiB, and each command has one 300-second
  deadline across reads, retries and backoff. A slow-drip server can no longer
  hang the CLI. Socket timeouts and truncated bodies now map to exit `1` with
  JSON on stderr instead of an uncaught exception. A network error during a
  write is never retried (the server may have applied it); the error says to
  read the target back first.
- Page ids and Jira issue keys are validated before they go into URL paths;
  a malformed one exits `2` (new `UsageError`) without making a request.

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
