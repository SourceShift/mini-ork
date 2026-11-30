"""``mini-ork plugin`` — install, list, verify and remove content packs.

A pack is a manifest-driven bundle of recipes, verifier scripts and skills
(see :mod:`mini_ork.packs`). This is the shell surface over that module.

Exit codes::

    0  ok
    1  a blocked install, lock drift or a failed recipe check
    2  usage or configuration error

The ``__main__`` guard below is load-bearing: the subcommand registry dispatches
this as ``python -m mini_ork.cli.plugin_cmd``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from mini_ork import packs
from mini_ork.context import RunContext


def _home() -> Path:
    home = RunContext.from_env().home
    return Path(home) if home else Path(".mini-ork")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mini-ork plugin",
        description="Install and manage packs of recipes, verifiers and skills.",
    )
    sub = parser.add_subparsers(dest="verb", required=True)

    inst = sub.add_parser(
        "install", help="install a pack from a path, git URL or index name"
    )
    inst.add_argument("source", metavar="PATH|GIT-URL|NAME")
    inst.add_argument("--ref", default=None, metavar="REF",
                      help="git tag, branch or full sha (secure tier: full sha)")
    inst.add_argument("--yes", action="store_true",
                      help="confirm without a prompt (simple tier only)")
    inst.add_argument("--replace", action="store_true",
                      help="back up and overwrite an existing foreign target")
    inst.add_argument("--allow-shadow", action="store_true",
                      help="allow a recipe id that shadows an engine recipe")
    inst.add_argument("--json", action="store_true",
                      help="emit a JSON summary; the review goes to stderr")

    lst = sub.add_parser("list", help="list installed packs from the lock")
    lst.add_argument("--json", action="store_true", help="emit JSON")

    ver = sub.add_parser("verify", help="re-hash locked files and report drift")
    ver.add_argument("name", nargs="?", metavar="NAME",
                     help="verify only this pack (default: all)")
    ver.add_argument("--json", action="store_true", help="emit JSON")

    rem = sub.add_parser("remove", help="delete the unmodified files of a pack")
    rem.add_argument("name", metavar="NAME")
    return parser


def _cmd_list(args, home: Path) -> int:
    try:
        lock = packs.list_packs(home)
    except packs.ConfigError as exc:
        sys.stderr.write(f"mini-ork plugin: {exc}\n")
        return packs.EXIT_USAGE
    if args.json:
        sys.stdout.write(json.dumps(lock, indent=2, sort_keys=True) + "\n")
        return packs.EXIT_OK
    if not lock:
        sys.stdout.write("No packs installed.\n")
        return packs.EXIT_OK
    for name in sorted(lock):
        entry = lock[name]
        files = entry.get("files") if isinstance(entry, dict) else {}
        count = len(files) if isinstance(files, dict) else 0
        version = entry.get("version", "?") if isinstance(entry, dict) else "?"
        source = entry.get("source", "?") if isinstance(entry, dict) else "?"
        sys.stdout.write(
            f"{name} {version}  {count} file(s)  source={source}\n"
        )
    return packs.EXIT_OK


def _cmd_verify(args, home: Path) -> int:
    try:
        code, problems = packs.verify_packs(home, args.name)
    except packs.ConfigError as exc:
        sys.stderr.write(f"mini-ork plugin: {exc}\n")
        return packs.EXIT_USAGE
    if args.json:
        sys.stdout.write(json.dumps(problems, indent=2, sort_keys=True) + "\n")
        return code
    if not problems:
        scope = args.name or "all packs"
        sys.stdout.write(f"OK: {scope} verified clean\n")
        return packs.EXIT_OK
    for problem in problems:
        pack = problem.get("pack")
        path = problem.get("path")
        reason = problem.get("reason")
        sys.stdout.write(f"DRIFT: {pack}: {path} ({reason})\n")
    return code


def _cmd_remove(args, home: Path) -> int:
    try:
        code, report = packs.remove_pack(home, args.name)
    except packs.ConfigError as exc:
        sys.stderr.write(f"mini-ork plugin: {exc}\n")
        return packs.EXIT_USAGE
    for rel in report["removed"]:
        sys.stdout.write(f"removed {rel}\n")
    for rel in report["kept"]:
        sys.stdout.write(f"kept {rel} (modified; not deleted)\n")
    for rel in report["skipped_symlink"]:
        sys.stdout.write(
            f"skipped {rel} (symlinked parent; not deleted)\n"
        )
    kept_total = len(report["kept"]) + len(report["skipped_symlink"])
    sys.stdout.write(
        f"Removed pack {report['pack']}: {len(report['removed'])} file(s) "
        f"deleted, {kept_total} kept.\n"
    )
    return code


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    home = _home()
    if args.verb == "install":
        try:
            return packs.install(
                args.source,
                home=home,
                ref=args.ref,
                assume_yes=args.yes,
                replace=args.replace,
                allow_shadow=args.allow_shadow,
                as_json=args.json,
            )
        except packs.ConfigError as exc:
            # A configuration error is a one-line exit-2 message, never a
            # traceback — wherever in install it was raised.
            sys.stderr.write(f"mini-ork plugin: {exc}\n")
            return packs.EXIT_USAGE
    if args.verb == "list":
        return _cmd_list(args, home)
    if args.verb == "verify":
        return _cmd_verify(args, home)
    if args.verb == "remove":
        return _cmd_remove(args, home)
    sys.stderr.write(f"mini-ork plugin: unknown verb {args.verb!r}\n")
    return packs.EXIT_USAGE


if __name__ == "__main__":
    raise SystemExit(main())
