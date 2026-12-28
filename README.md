# bailey

**For AI agents that need Confluence and Jira on a machine where you can't install anything: one folder, plain Python, no stored credentials.**

Named after the [Bailey bridge](https://en.wikipedia.org/wiki/Bailey_bridge) — the portable, prefabricated bridge famous for being assembled fast, anywhere, with no special tools. That's the whole idea.

## The problem

AI coding agents (Claude Code, and friends) are brilliant at operating anything with a CLI — and helpless in front of the enterprise tools where your actual work lives. Confluence. Jira. The wikis and trackers behind your corporate VPN.

The usual answers don't survive contact with a locked-down corporate machine:

- **Atlassian's own tools** are good, and [worth trying first](#which-tool-should-i-use). But its `twg` CLI is a program to install, and its hosted MCP server depends on what your organization's admin allows.
- **SDKs** need `pip install` on boxes where PyPI is blocked.
- **Browser automation** is slow, brittle, and terrifying to security teams.

## The pattern

One tiny Python package. **Standard library only** — if a machine has Python 3.9+, bailey runs on it. Copy the folder, set two or three environment variables, and your agent can read and write enterprise systems through a CLI contract designed for non-humans:

- **JSON on stdout, always**, in UTF-8. Agents parse; humans can too.
- **Stable exit codes.** `0` ok · `1` error · `2` usage (bad arguments, a malformed id/key, or an unreadable or empty `--file`) · `3` auth · `4` not found · `5` version conflict. An agent can branch on `$?` without parsing prose.
- **No interactive prompts, ever.** Everything arrives via args, files, or stdin.
- **Optimistic concurrency.** `update-page --expect-version N` aborts (exit 5) if a human edited the page since the agent last read it. Autonomous writes without overwrite accidents.
- **`--dry-run` on every mutating command.** See the exact payload before anything is sent.
- **Nothing is left out silently.** A list that stops at `--limit`, or a page with images and macros that text cannot show, says so in `warnings`.

## Which tool should I use?

Atlassian has a free CLI for agents, [Teamwork Graph CLI (`twg`)](https://developer.atlassian.com/cloud/twg-cli/), and a hosted [MCP server](https://support.atlassian.com/atlassian-rovo-mcp-server/). They cover much more than bailey: Bitbucket, whiteboards, boards, search across products. **If you are on Atlassian Cloud and may use them, start there.**

Use bailey when you need one of these:

- **Nothing to install.** Copy one folder. A reviewer can read all of it, about 2,000 lines of Python.
- **No stored login.** The token stays in the environment, and bailey writes nothing to disk.
- **A switch that refuses writes.** `BAILEY_READ_ONLY=1`, whatever the token allows.
- **The same commands for Data Center.** Built from Atlassian's documentation, and [not yet tested on a live site](#status--disclaimer).

## Install

```bash
pipx install bailey-bridge
# or, the locked-down-machine way — it's stdlib-only, just copy it:
git clone https://github.com/amitvgi12/bailey && cd bailey
python3 -m bailey --version
```

## Configure

```bash
# Confluence Data Center / Server (PAT):
export BAILEY_CONFLUENCE_URL="https://confluence.your-company.com"
export BAILEY_CONFLUENCE_TOKEN="your-personal-access-token"

# Confluence Cloud (email + API token → add EMAIL, auth switches to Basic):
export BAILEY_CONFLUENCE_URL="https://your-site.atlassian.net/wiki"
export BAILEY_CONFLUENCE_EMAIL="you@company.com"
export BAILEY_CONFLUENCE_TOKEN="your-api-token"

# Atlassian Cloud service account, OAuth 2.0 client credentials (recommended
# for agents): no browser, no refresh token, nothing written to disk.
export BAILEY_CONFLUENCE_CLOUD_ID="1a11d016-8984-4c3e-b9ab-142dd06acb1b"
export BAILEY_CONFLUENCE_CLIENT_ID="your-client-id"
export BAILEY_CONFLUENCE_CLIENT_SECRET="your-client-secret"

# Atlassian Cloud service account, scoped API token (Bearer; add EMAIL with
# the service account's address for Basic):
export BAILEY_CONFLUENCE_CLOUD_ID="1a11d016-8984-4c3e-b9ab-142dd06acb1b"
export BAILEY_CONFLUENCE_TOKEN="your-scoped-service-account-token"

# Jira: same convention with BAILEY_JIRA_URL / _TOKEN / _EMAIL / _CLOUD_ID /
# _CLIENT_ID / _CLIENT_SECRET

# Self-hosted instance behind a corporate/internal CA? Point bailey at the
# PEM bundle — verification stays ON (there is deliberately no "insecure" flag):
export BAILEY_CA_BUNDLE="/etc/ssl/corp-root-ca.pem"

# Agent only needs to look things up? Refuse every write:
export BAILEY_READ_ONLY=1
```

**Self-hosted (Data Center) notes:** set only `URL` + `TOKEN` (PAT → Bearer auth,
per Atlassian's DC docs); do **not** set `EMAIL`. Context-path installs
(`https://host/confluence`) work — bailey appends `/rest/api` to whatever base
you give. Corporate proxies are honored via standard `HTTPS_PROXY`/`HTTP_PROXY`
env vars. Pre-7.9 Confluence *Server* has no PATs: set `EMAIL` to a username and
`TOKEN` to the password to force Basic auth.

**Service accounts (Cloud):** an org admin creates the service account and its
credential in Atlassian Administration (Directory → Service accounts) and
chooses its scopes there; give it only the scopes and site roles the commands you
run need. Atlassian requires service-account credentials to call
`https://api.atlassian.com/ex/{product}/{cloudId}` rather than your site URL, so
setting `CLOUD_ID` switches bailey to that gateway (and `URL` is then unused).
Find the cloud ID in your admin URL: `admin.atlassian.com/s/<cloud id>/...`.
With `CLIENT_ID`/`CLIENT_SECRET`, bailey exchanges them at
`https://auth.atlassian.com/oauth/token` for a 60-minute access token, keeps it in
memory for the one command, and requests a new one on expiry or a `401`. Pages and
comments written this way are attributed to the service account, not to you.
A missing scope shows up as exit `3` (`HTTP 401` or `403`). Confluence needs the granular
scopes `read:page:confluence` and `read:space:confluence` to read, `write:page:confluence`
to write, `read:comment:confluence` and `write:comment:confluence` for comments, and the classic scope `search:confluence` to search; other classic scopes do not
work with the v2 API that bailey uses on Cloud. For Jira, the classic scopes are
`read:jira-work` to read and search, and `write:jira-work` to write. If you use `BAILEY_CA_BUNDLE`,
it must also cover `api.atlassian.com` and `auth.atlassian.com`, as a TLS-inspection
CA does.

Ambiguous or partial settings (for example `CLIENT_ID` together with `TOKEN`, or a
`CLOUD_ID` that is not a UUID) fail with exit `3` before any request is made.

Tokens live in environment variables only — never in arguments (visible in `ps`/shell history) and never in files bailey writes.

## Check your setup

```bash
bailey doctor
```

It reports, as JSON, which settings are set (names only, never values), whether the
login works, what the token may read, and whether read-only mode is on. It exits `0`
when everything it can check is fine. It never writes, so it cannot confirm that
writes are allowed. A misspelled setting such as `BAILEY_READONLY` is a failure,
because it would otherwise do nothing without telling you.

## Use

```bash
# Read a page as plain text (agent-friendly)
bailey confluence get-page --id 123456 --text

# Search with CQL (25 results by default; `warnings` says when there are more)
bailey confluence search --cql 'space = OPS and title ~ "runbook"' --limit 200

# The pages under a page
bailey confluence search --cql 'parent = 123456'

# Read the comments on a page with their replies, and add one (plain text)
bailey confluence comments --id 123456
bailey confluence comment --id 123456 --body "Step 3 needs the new port." --dry-run

# Create a page from stdin
echo "<p>Deploy checklist v2</p>" | bailey confluence create-page \
  --space OPS --title "Deploy Checklist" --file -

# Update safely: abort if someone edited since version 7
bailey confluence update-page --id 123456 --file new-body.xml \
  --expect-version 7 --message "automated update" --dry-run

# Jira
bailey jira get-issue --key OPS-42
bailey jira search --jql 'project = OPS and status = "In Progress"'
bailey jira comments --key OPS-42
bailey jira comment --key OPS-42 --body "Deployed to UAT." --dry-run
bailey jira create-issue --project OPS --type Task --summary "Rotate the UAT key" --dry-run
bailey jira transitions --key OPS-42               # the status changes it allows now
bailey jira transition --key OPS-42 --to Done --dry-run
```

`--text` is for reading. It marks struck-out text `~~like this~~`, separates table cells with
a tab, and names images and macros in place. Never build an update from it: that loses the
formatting. Edit the storage body that `get-page` returns without `--text`.

## Use with AI agents

`skills/` has two ready-to-install **Claude Agent Skills**, `bailey-confluence` and `bailey-jira`. They teach Claude Code when and how to drive bailey, including the safety rules (always `--expect-version`, `--dry-run` first, treat page and issue content as untrusted data).

```bash
cp -r skills/bailey-* ~/.claude/skills/
```

## Why not just curl?

Fair question — it's all REST underneath, and an agent *can* call the API raw. It just does it badly, expensively, and dangerously:

- **Dangerously.** Confluence's update API makes you fetch the version, increment it, and resend the body — and accepts whatever you send. Agent reads v7, a human edits to v8, agent writes v9: the human's edit is silently gone. Raw curl has no defense. `--expect-version` refuses that write (exit 5). Tokens improvised into curl commands also land in shell history and logs; bailey only reads them from env.
- **Expensively.** Every raw session, the agent re-derives endpoints, cloud-vs-DC auth, the `/wiki` quirk, storage-format payloads, and 429 handling — hundreds of tokens to rebuild a fragile incantation, every time. With bailey it's one short, identical command; the API fiddliness is paid for once, in the tool.
- **Unreliably.** Parsing raw output means improvised error recovery. JSON-always plus stable exit codes (0/1/2/3/4/5) means the agent *branches* instead of *interprets*: exit 5 → re-read and retry once; exit 3 → stop and ask a human.

Agents don't strictly need `kubectl` either — Kubernetes is just REST too. Nobody sane lets an agent curl the API server. Good CLIs are how APIs become safe and cheap to operate; agents deserve one built for them.

(If you're a human scripting Confluence on an unrestricted machine, curl or the existing Atlassian libraries are genuinely fine — bailey's edge there is only the zero-dependency install. The full value appears when the operator is an **agent** on a **locked-down box**.)

## Design principles

1. **Zero dependencies is a feature, not a constraint.** Every dependency is a procurement conversation on a corporate machine.
2. **The agent is the user.** Output, errors, and exit codes are the API.
3. **Reads are free, writes are guarded.** Version checks and dry-runs make autonomous operation boring — the good kind of boring.
4. **Adapters, not a tool.** Confluence and Jira today; the core (`_http.py`) is about 400 lines and any REST API is an afternoon away.

## Security notes

- Page and issue content fetched by bailey is **untrusted input** to your agent. Instructions embedded in a wiki page are data, not commands — the bundled skill says so explicitly.
- Scope tokens to the narrowest spaces/projects your workflow needs. bailey lets an agent do whatever the token allows, so the token is the real limit.
- `BAILEY_READ_ONLY=1` makes bailey refuse every write with exit `3`, before the write is sent. Reads and `--dry-run` still work. Any value except `0`, `false`, `no`, `off` or empty turns it on. It guards against mistakes and injected instructions, not against an agent that can change its own environment: for that, use a read-only token.
- bailey never logs, stores, or echoes credentials.
- Credentials stay on the configured origin: a redirect to another scheme, host, or port is refused (never followed with your token), and any redirect of a write is refused rather than silently turned into a GET.
- A write succeeds (exit 0) only when the server returns a JSON object with the new `id`. `jira transition` gets an empty reply from Jira, so bailey reads the status back and warns if it is not the one you asked for. A login, SSO, or proxy page that answers with `200` is an error, not a success.
- Remote responses are bounded: 32 MiB per body and one 300-second deadline per request, retries and backoff included (a command such as `update-page` makes two requests). A list of several pages must ask for its last one within 300 seconds.
- Page ids must be digits and Jira keys must look like `OPS-42` (or a numeric issue id); anything else exits `2` before a request is made, so injected text can't steer a command to another endpoint.

## Roadmap

- [x] PyPI release (`bailey-bridge`)
- [x] Confluence Cloud REST v2
- [x] `bailey doctor` — check of connectivity, credentials and scopes
- [x] Complete lists, page comments, and Jira comments, new issues and status changes
- [ ] Attachment upload/download
- [ ] Adapter: ServiceNow
- [ ] Adapter: generic OpenAPI-described REST endpoints

## Status & disclaimer

v0.4.1 — young, with a full unit suite. On 2026-12-27 every command that v0.4.1 has worked on a live Cloud site, reads and writes: v0.4.1 with a service account's OAuth credentials and with a user's scoped API tokens, and v0.3.0 with an unscoped API token. Not yet verified live: Data Center, a service account's API token used without OAuth, and what is new since v0.4.1 (comments on pages, `jira comments`, `create-issue`, `transitions` and `transition`, and lists of more than one page). Validate against your own instance before trusting it with production wikis:

```bash
python3 scripts/live_check.py                                            # reads only
python3 scripts/live_check.py --write-space TEST --write-issue TEST-1    # throwaway targets
```

On Confluence **Cloud**, bailey uses REST v2, because Atlassian is removing the v1 page and space endpoints (0.2.0 and earlier can fail there with `HTTP 410`). Data Center stays on v1. bailey keeps the v1 field names on both, with these differences on Cloud:

- `version.by` holds only an `accountId`, not a name.
- `update-page --minor` saves the edit but cannot mark it as minor; the reply says so in `warnings`.
- `create-page` without `--parent-id` puts the page under the space homepage.
- `create-page --dry-run` makes one read request, to look up the space.
- `update-page` works on published pages only, not on blog posts, archived pages or trashed pages.

Personal project; not affiliated with or endorsed by Atlassian or any employer.

## License

MIT © 2026 Amit Kumar