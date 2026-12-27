#!/usr/bin/env python3
"""Check bailey against a real Confluence and/or Jira site.

Uses the same BAILEY_* environment variables as bailey itself. Products whose
variables are not set are skipped. By default it only reads:

    python3 scripts/live_check.py

Writes happen only where you name a target. Use a throwaway space and issue:

    python3 scripts/live_check.py --write-space TEST --write-issue TEST-1

--write-space creates one page and leaves it there for you to delete.
Page and issue content is never printed, and neither are credentials.
Exit status: 0 when every check passed, else 1.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bailey._http import BridgeError, ConflictError  # noqa: E402
from bailey.confluence import Confluence  # noqa: E402

failures = 0


def report(ok: bool, name: str, detail: str = "") -> None:
    global failures
    failures += not ok
    print(("PASS  " if ok else "FAIL  ") + name + (f": {detail}" if detail else ""))


def bailey(name: str, *args: str, stdin: str = "", expect: int = 0):
    """Run one real bailey command; return its JSON, or None if it went wrong."""
    proc = subprocess.run([sys.executable, "-m", "bailey", *args], cwd=ROOT,
                          input=stdin, capture_output=True, encoding="utf-8")
    ok = proc.returncode == expect
    detail = "" if ok else (f"exit {proc.returncode}, expected {expect}: "
                            + proc.stderr.strip()[-300:])
    report(ok, name, detail)
    return json.loads(proc.stdout) if ok and expect == 0 else None


def configured(service: str) -> bool:
    return any(os.environ.get(f"BAILEY_{service}_{v}") for v in ("URL", "CLOUD_ID"))


def check_confluence(space: str | None) -> None:
    bailey("confluence spaces", "confluence", "spaces")
    found = bailey("confluence search", "confluence", "search",
                   "--cql", "type = page", "--limit", "1")
    results = (found or {}).get("results") or []
    if results:
        bailey("confluence get-page", "confluence", "get-page",
               "--id", str(results[0]["id"]), "--text")
    else:
        print("SKIP  confluence get-page: search returned no page to read")
    if not space:
        print("SKIP  confluence writes: pass --write-space KEY")
        return

    title = "bailey live check " + time.strftime("%Y-%m-%d %H:%M:%S")
    create = ("confluence", "create-page", "--space", space, "--title", title,
              "--file", "-")
    bailey("confluence create-page --dry-run", *create, "--dry-run", stdin="<p>one</p>")
    page = bailey("confluence create-page", *create, stdin="<p>one</p>")
    if not page:
        return
    pid = str(page["id"])
    update = ("confluence", "update-page", "--id", pid, "--file", "-")
    bailey("update-page --dry-run", *update, "--expect-version", "1", "--dry-run",
           stdin="<p>two</p>")
    if not bailey("update-page", *update, "--expect-version", "1", stdin="<p>two</p>"):
        return
    bailey("update-page with a stale --expect-version exits 5", *update,
           "--expect-version", "1", stdin="<p>three</p>", expect=5)

    # The race --expect-version cannot see: someone saves between bailey's read
    # and its write. The live version is now 2, so a second "version 2" is stale.
    name = "Confluence itself rejects an out-of-date version number"
    body = {"value": "<p>stale</p>", "representation": "storage"}
    client = Confluence.from_env()
    try:
        if client.cloud:
            client._req_v2("PUT", f"/pages/{pid}", json_body={
                "id": pid, "status": "current", "title": title,
                "version": {"number": 2}, "body": body})
        else:
            client._req("PUT", f"/content/{pid}", json_body={
                "type": "page", "title": title, "version": {"number": 2},
                "body": {"storage": body}})
        report(False, name, "it was ACCEPTED, so a concurrent edit can be lost")
    except ConflictError:
        report(True, name)
    except BridgeError as err:
        report(False, name, f"unclear, it answered {err}")
    print(f"NOTE  delete the test page when done: id {pid}, {title!r}")


def check_jira(issue: str | None) -> None:
    # Jira Cloud rejects a query with no search restriction.
    found = bailey("jira search", "jira", "search", "--jql",
                   "created >= -3650d order by created desc", "--limit", "1")
    issues = (found or {}).get("issues") or []
    if issues:
        bailey("jira get-issue", "jira", "get-issue", "--key", issues[0]["key"])
    else:
        print("SKIP  jira get-issue: search returned no issue to read")
    if issue:
        bailey("jira comment", "jira", "comment", "--key", issue,
               "--body", "bailey live check")
    else:
        print("SKIP  jira comment: pass --write-issue KEY")


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--write-space", metavar="KEY")
    parser.add_argument("--write-issue", metavar="KEY")
    args = parser.parse_args()

    ran = False
    for service, check, target in (("CONFLUENCE", check_confluence, args.write_space),
                                   ("JIRA", check_jira, args.write_issue)):
        if configured(service):
            ran = True
            check(target)
        else:
            print(f"SKIP  {service.lower()}: no BAILEY_{service}_* variables set")
    if not ran:
        print("Nothing was checked.")
        return 1
    print(f"\n{failures} failed" if failures else "\nAll checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
