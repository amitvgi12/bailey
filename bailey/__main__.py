"""bailey CLI — portable bridges for AI agents into enterprise APIs.

Agent-first contract:
- Output is ALWAYS JSON on stdout. Humans get the same truth agents do.
- Errors are JSON on stderr with stable exit codes:
      0 ok · 1 error · 2 usage · 3 auth · 4 not found · 5 version conflict
- No interactive prompts, ever. Everything comes from args, files, or stdin.
- Mutating commands support --dry-run, and BAILEY_READ_ONLY=1 refuses them all.
"""
from __future__ import annotations

import argparse
import io
import json
import sys

from . import __version__, doctor
from ._http import BridgeError, UsageError, is_text
from .confluence import Confluence
from .jira import Jira


def _emit(data) -> None:
    try:
        text = json.dumps(data, indent=2, ensure_ascii=False)
    except RecursionError:
        raise BridgeError("the reply is nested too deeply to print") from None
    print(text)


def _fail(err: BridgeError) -> None:
    print(json.dumps({"error": str(err), "exit_code": err.exit_code}),
          file=sys.stderr)
    sys.exit(err.exit_code)


def _check_text(args: argparse.Namespace) -> None:
    for name, value in vars(args).items():
        # A file name may hold any bytes: it is opened, never sent.
        if name != "file" and isinstance(value, str) and not is_text(value):
            raise UsageError(f"--{name.replace('_', '-')} is not valid UTF-8 text; "
                             "nothing was sent")


def _read_body(path: str) -> str:
    """Read a page body as UTF-8 text, from a file or from stdin ('-')."""
    try:
        if path != "-":
            with open(path, "r", encoding="utf-8") as fh:
                body = fh.read()
        elif sys.stdin is None:
            raise OSError("stdin is closed")
        else:
            # Left alone, stdin follows the locale, which can garble the text or
            # let bad bytes through to the page.
            sys.stdin.reconfigure(encoding="utf-8", errors="strict")
            body = sys.stdin.read()
    except UnicodeDecodeError as err:
        raise UsageError(f"--file must be UTF-8 text: {err}") from None
    except OSError as err:
        raise UsageError(f"cannot read --file: {err}") from None
    # Usually a command that failed before the pipe; sending it blanks the page.
    if not body.strip():
        raise UsageError("--file is empty; to blank a page on purpose, send <p></p>")
    return body


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="bailey",
        description="Portable bridges for AI agents into enterprise APIs. "
                    "Zero dependencies, JSON-only output, stable exit codes.")
    p.add_argument("--version", action="version", version=f"bailey {__version__}")
    services = p.add_subparsers(dest="service", required=True)

    # ---------------------------------------------------------- confluence
    conf = services.add_parser("confluence", help="Confluence bridge")
    cc = conf.add_subparsers(dest="command", required=True)

    gp = cc.add_parser("get-page", help="Fetch a page (storage body + version)")
    gp.add_argument("--id", required=True)
    gp.add_argument("--text", action="store_true",
                    help="return plain text instead of storage format")

    se = cc.add_parser("search", help="Search content with CQL")
    se.add_argument("--cql", required=True)
    se.add_argument("--limit", type=int, default=25)

    cc.add_parser("spaces", help="List visible spaces")

    cp = cc.add_parser("create-page", help="Create a page from a storage-format file")
    cp.add_argument("--space", required=True)
    cp.add_argument("--title", required=True)
    cp.add_argument("--file", required=True, help="storage-format body ('-' = stdin)")
    cp.add_argument("--parent-id")
    cp.add_argument("--dry-run", action="store_true")

    up = cc.add_parser("update-page",
                       help="Update a page with optimistic version safety")
    up.add_argument("--id", required=True)
    up.add_argument("--file", help="new storage-format body ('-' = stdin)")
    up.add_argument("--title")
    up.add_argument("--expect-version", type=int,
                    help="abort with exit 5 if the live version differs")
    up.add_argument("--message", default="", help="version comment")
    up.add_argument("--minor", action="store_true")
    up.add_argument("--dry-run", action="store_true")

    # -------------------------------------------------------------- doctor
    services.add_parser("doctor", help="Check settings, login and read access "
                                       "(read-only)")

    # ---------------------------------------------------------------- jira
    jira = services.add_parser("jira", help="Jira bridge")
    jc = jira.add_subparsers(dest="command", required=True)

    gi = jc.add_parser("get-issue", help="Fetch an issue")
    gi.add_argument("--key", required=True)

    js = jc.add_parser("search", help="Search issues with JQL")
    js.add_argument("--jql", required=True)
    js.add_argument("--limit", type=int, default=25)

    jm = jc.add_parser("comment", help="Add a comment to an issue")
    jm.add_argument("--key", required=True)
    jm.add_argument("--body", required=True)
    jm.add_argument("--dry-run", action="store_true")

    return p


def main(argv=None) -> None:
    # Left alone, stdout follows the locale, and a character outside it would
    # crash bailey after a write that succeeded. Half a surrogate pair is the one
    # thing UTF-8 cannot carry; backslashreplace writes it as a JSON escape.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    args = build_parser().parse_args(argv)
    try:
        _check_text(args)
        if args.service == "doctor":
            report, code = doctor.run()
            _emit(report)
            if code:
                sys.exit(code)
        elif args.service == "confluence":
            client = Confluence.from_env()
            if args.command == "get-page":
                _emit(client.page_text(args.id) if args.text
                      else client.get_page(args.id))
            elif args.command == "search":
                _emit(client.search(args.cql, args.limit))
            elif args.command == "spaces":
                _emit(client.spaces())
            elif args.command == "create-page":
                _emit(client.create_page(args.space, args.title,
                                         _read_body(args.file),
                                         parent_id=args.parent_id,
                                         dry_run=args.dry_run))
            elif args.command == "update-page":
                body = None if args.file is None else _read_body(args.file)
                _emit(client.update_page(
                    args.id, storage_body=body, title=args.title,
                    expect_version=args.expect_version,
                    message=args.message, minor_edit=args.minor,
                    dry_run=args.dry_run))
        elif args.service == "jira":
            client = Jira.from_env()
            if args.command == "get-issue":
                _emit(client.get_issue(args.key))
            elif args.command == "search":
                _emit(client.search(args.jql, args.limit))
            elif args.command == "comment":
                _emit(client.add_comment(args.key, args.body,
                                         dry_run=args.dry_run))
    except BridgeError as err:
        _fail(err)


if __name__ == "__main__":
    main()
