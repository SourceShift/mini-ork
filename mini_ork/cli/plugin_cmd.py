"""``mini-ork plugin`` — install, search, inspect, verify, remove and publish packs.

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

import yaml

from mini_ork import packs, plugin_index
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
    inst.add_argument("--path", default=None, metavar="SUBDIR",
                      help="directory inside the source that holds mini-ork-pack.yaml "
                           "(a repository of many packs); relative, no `..`")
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

    search = sub.add_parser("search", help="list packs across local and remote indexes")
    search.add_argument("term", nargs="?", default=None, metavar="TERM")
    search.add_argument("--json", action="store_true", help="emit JSON")
    search.add_argument("--refresh", action="store_true",
                        help="re-fetch remote indexes instead of using the cache")

    info = sub.add_parser("info", help="show the merged index entry for a pack")
    info.add_argument("name", metavar="NAME")
    info.add_argument("--json", action="store_true", help="emit JSON")

    pack = sub.add_parser("pack", help="assemble a publishable pack from this home")
    pack.add_argument("out_dir", metavar="OUT_DIR")
    pack.add_argument("--name", required=True, metavar="N")
    pack.add_argument("--version", required=True, metavar="V")
    pack.add_argument("--description", default="", metavar="D")
    pack.add_argument("--recipe", action="append", default=[], metavar="ID")
    pack.add_argument("--skill", action="append", default=[], metavar="NAME")
    pack.add_argument("--verifier", action="append", default=[], metavar="PATH")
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


_DESC_WIDTH = 48


def _sanitise(value) -> str:
    """Render one display field with control characters and breaks escaped.

    An index is third-party content: a description carrying ``ESC [31m`` or a
    raw newline must not reach the terminal as an escape sequence or forge an
    extra output line. Every control character (C0, C1 and DEL) becomes a
    visible ``\\xNN`` escape and a line break becomes ``\\n`` / ``\\r``. The
    ``--json`` path bypasses this: JSON already encodes those characters.
    """
    text = "" if value is None else str(value)
    out: list[str] = []
    for char in text:
        code = ord(char)
        if char == "\n":
            out.append("\\n")
        elif char == "\r":
            out.append("\\r")
        elif char == "\t":
            out.append("\\t")
        elif code < 0x20 or 0x7F <= code <= 0x9F:
            out.append(f"\\x{code:02x}")
        else:
            out.append(char)
    return "".join(out)


def _short(text, width: int = _DESC_WIDTH) -> str:
    text = " ".join(str(text or "").split())
    if len(text) <= width:
        return text
    return text[: width - 3] + "..."


def _installed_version(lock: dict, name: str) -> str | None:
    entry = lock.get(name)
    if isinstance(entry, dict):
        version = entry.get("version")
        if isinstance(version, str) and version:
            return version
    return None


def _entry_tags(entry: dict) -> list:
    tags = entry.get("tags")
    return tags if isinstance(tags, list) else []


def _cmd_search(args, home: Path) -> int:
    try:
        view = plugin_index.load_merged_index(home, refresh=args.refresh)
        lock = packs.read_lock(home)
    except packs.ConfigError as exc:
        sys.stderr.write(f"mini-ork plugin: {exc}\n")
        return packs.EXIT_USAGE

    term = args.term.lower() if args.term else None
    rows: list[dict] = []
    for name in sorted(view.entries):
        merged = view.entries[name]
        entry = merged.entry
        tags = _entry_tags(entry)
        haystack = " ".join(
            [name, str(entry.get("description") or ""), " ".join(tags)]
        ).lower()
        if term and term not in haystack:
            continue
        description = entry.get("description")
        version = entry.get("version")
        rows.append(
            {
                "name": name,
                "version": version if isinstance(version, str) else "",
                "description": (
                    description if isinstance(description, str) else ""
                ),
                "source": merged.source,
                "pinned": plugin_index.entry_is_pinned(entry),
                "installed_version": _installed_version(lock, name),
                "tags": tags,
                "homepage": entry.get("homepage"),
                "git": entry.get("git"),
                "ref": entry.get("ref"),
                "sha256": entry.get("sha256"),
            }
        )

    if args.json:
        sys.stdout.write(json.dumps(rows, indent=2, sort_keys=True) + "\n")
        return packs.EXIT_OK
    if not rows:
        sys.stdout.write("No packs found.\n")
        return packs.EXIT_OK

    sys.stdout.write(
        f"{'NAME':<28} {'VERSION':<12} {'PIN':<9} {'SOURCE':<40} DESCRIPTION\n"
    )
    for row in rows:
        pinned = "pinned" if row["pinned"] else "unpinned"
        name = _sanitise(row["name"])
        version = _short(_sanitise(row["version"]), 12)
        source = _short(_sanitise(row["source"]), 40)
        description = _short(_sanitise(row["description"]))
        line = (
            f"{name:<28} {version:<12} {pinned:<9} "
            f"{source:<40} {description}"
        )
        if row["installed_version"]:
            installed = _sanitise(row["installed_version"])
            line += f" [installed {installed}]"
        sys.stdout.write(line.rstrip() + "\n")
    return packs.EXIT_OK


def _cmd_info(args, home: Path) -> int:
    try:
        view = plugin_index.load_merged_index(home)
    except packs.ConfigError as exc:
        sys.stderr.write(f"mini-ork plugin: {exc}\n")
        return packs.EXIT_USAGE

    merged = view.entries.get(args.name)
    if merged is None:
        if args.name in view.errors:
            # The entry exists but is invalid: that entry is the config error.
            sys.stderr.write(f"mini-ork plugin: {view.errors[args.name]}\n")
            return packs.EXIT_USAGE
        sys.stderr.write(
            f"mini-ork plugin: no such pack {args.name!r} in any index\n"
        )
        return packs.EXIT_USAGE
    entry = merged.entry
    payload = {
        "name": merged.name,
        "source": merged.source,
        "git": entry.get("git"),
        "ref": entry.get("ref"),
        "path": entry.get("path"),
        "sha256": entry.get("sha256"),
        "pinned": plugin_index.entry_is_pinned(entry),
        "version": entry.get("version"),
        "description": entry.get("description"),
        "tags": _entry_tags(entry),
        "homepage": entry.get("homepage"),
    }
    if args.json:
        sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        return packs.EXIT_OK

    sys.stdout.write(f"Pack: {_sanitise(merged.name)}\n")
    sys.stdout.write(f"Source: {_sanitise(merged.source)}\n")
    sys.stdout.write(
        f"Git: {_sanitise(entry.get('git') or '(unset)')}\n"
    )
    sys.stdout.write(
        f"Ref: {_sanitise(entry.get('ref') or '(unset)')}\n"
    )
    if isinstance(entry.get("path"), str):
        sys.stdout.write(f"Path: {_sanitise(entry['path'])}\n")
    sys.stdout.write(
        f"sha256: {_sanitise(entry.get('sha256') or '(unset)')}\n"
    )
    sys.stdout.write(
        "Pinned: " + ("yes" if payload["pinned"] else "no") + "\n"
    )
    if isinstance(entry.get("version"), str):
        sys.stdout.write(f"Version: {_sanitise(entry['version'])}\n")
    if isinstance(entry.get("description"), str):
        sys.stdout.write(
            f"Description: {_sanitise(entry['description'])}\n"
        )
    if payload["tags"]:
        tags = ", ".join(_sanitise(tag) for tag in payload["tags"])
        sys.stdout.write(f"Tags: {tags}\n")
    if isinstance(entry.get("homepage"), str):
        sys.stdout.write(f"Homepage: {_sanitise(entry['homepage'])}\n")
    return packs.EXIT_OK


def _cmd_pack(args, home: Path) -> int:
    try:
        built = packs.create_pack(
            args.out_dir,
            name=args.name,
            version=args.version,
            description=args.description,
            home=home,
            recipe_ids=args.recipe,
            skill_names=args.skill,
            verifier_paths=args.verifier,
        )
    except packs.ConfigError as exc:
        sys.stderr.write(f"mini-ork plugin: {exc}\n")
        return packs.EXIT_USAGE

    for rel, pattern in built.risky:
        sys.stderr.write(
            f"warning: {rel}: risky command pattern {pattern!r}; a secure-tier "
            "install would block this\n"
        )
    manifest = built.manifest
    sys.stdout.write(
        f"Packed {manifest.name} {manifest.version} into {built.root}\n"
    )
    sys.stdout.write(f"canonical_digest: {built.digest}\n\n")
    # Let PyYAML quote and escape the values: a description may contain a
    # quote, a backslash or a colon, and hand-rolled double quotes would print
    # an entry that does not parse.
    entry: dict = {
        "git": "<fill in>",
        "ref": "<fill in>",
        "sha256": built.digest,
        "version": manifest.version,
    }
    if manifest.description:
        entry["description"] = manifest.description
    sys.stdout.write("# index entry (paste under `packs:` in an index)\n")
    sys.stdout.write(
        yaml.safe_dump(
            {manifest.name: entry}, sort_keys=False, default_flow_style=False
        )
    )
    return packs.EXIT_OK


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    home = _home()
    if args.verb == "install":
        try:
            return packs.install(
                args.source,
                home=home,
                ref=args.ref,
                path=args.path,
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
    if args.verb == "search":
        return _cmd_search(args, home)
    if args.verb == "info":
        return _cmd_info(args, home)
    if args.verb == "pack":
        return _cmd_pack(args, home)
    sys.stderr.write(f"mini-ork plugin: unknown verb {args.verb!r}\n")
    return packs.EXIT_USAGE


if __name__ == "__main__":
    raise SystemExit(main())
