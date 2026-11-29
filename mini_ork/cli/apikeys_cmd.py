"""``mini-ork apikeys`` — mint, list, revoke and inspect the API key store.

Dispatched as ``python -m mini_ork.cli.apikeys_cmd`` by the subcommand
registry, so this module exposes ``main(argv)`` and an ``if __name__ ==
"__main__"`` guard (without the guard the module import is a silent no-op).

The home root is ``MINI_ORK_HOME``, falling back to ``.mini-ork`` under the
current directory — the same contract the rest of the CLI uses (and the same
one the vault reads). ``MINI_ORK_ROOT`` is deliberately *not* a home: it names
the engine checkout, and writing the key store or the simple-tier pepper there
would put them in a tracked tree.

No subcommand accepts a token as an argument: the token exists only in the
``create`` output, so there is no ``verify`` subcommand and no token flag.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from mini_ork import apikeys
from mini_ork.context import RunContext


def _home() -> Path:
    home = RunContext.from_env().home
    return Path(home) if home else Path(".mini-ork")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mini-ork apikeys",
        description="Manage scoped, expiring, revocable API keys.",
    )
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    create = sub.add_parser(
        "create", help="mint a key; the token is printed exactly once"
    )
    create.add_argument("--label", required=True, help="human-readable label")
    create.add_argument(
        "--scope",
        dest="scopes",
        action="append",
        default=[],
        metavar="SCOPE",
        help="'*' (simple tier) or 'recipe:<id>'; repeat the flag for more than one",
    )
    create.add_argument(
        "--expires-days", type=int, default=None, metavar="N", help="days until expiry"
    )
    create.add_argument(
        "--role",
        default=None,
        metavar="ROLE",
        help="team role: viewer, operator or admin (validated by the store)",
    )
    create.add_argument("--json", dest="as_json", action="store_true", help="emit JSON")

    listing = sub.add_parser("list", help="list keys")
    listing.add_argument("--json", dest="as_json", action="store_true", help="emit JSON")

    revoke = sub.add_parser("revoke", help="revoke a key by id")
    revoke.add_argument("key_id", metavar="KEY_ID")

    role_cmd = sub.add_parser("set-role", help="set or clear a key's team role")
    role_cmd.add_argument("key_id", metavar="KEY_ID")
    role_cmd.add_argument(
        "role",
        metavar="ROLE",
        help="viewer, operator, admin, or 'none' to clear",
    )

    sub.add_parser("tier", help="show the configured tier and whether it is ready")
    return parser


def _cmd_create(ns: argparse.Namespace) -> int:
    token, record = apikeys.create_key(
        _home(),
        label=ns.label,
        scopes=list(ns.scopes),
        expires_days=ns.expires_days,
        role=ns.role,
    )
    if ns.as_json:
        sys.stdout.write(json.dumps({"token": token, "key": record}) + "\n")
    else:
        sys.stdout.write(token + "\n")
    sys.stdout.flush()
    sys.stderr.write("store it now; it cannot be shown again\n")
    return 0


def _cmd_list(ns: argparse.Namespace) -> int:
    records = apikeys.list_keys(_home())
    if ns.as_json:
        sys.stdout.write(json.dumps(records) + "\n")
        return 0
    headers = ("KEY_ID", "LABEL", "ROLE", "SCOPES", "STATUS", "EXPIRES")
    rows = [
        (
            record["key_id"],
            str(record.get("label") or ""),
            str(record.get("role") or "-"),
            ",".join(record.get("scopes") or []),
            record.get("status") or "",
            record.get("expires_at") or "-",
        )
        for record in records
    ]
    widths = [
        max(len(headers[i]), *(len(row[i]) for row in rows))
        for i in range(len(headers))
    ]
    lines = ["  ".join(cell.ljust(widths[i]) for i, cell in enumerate(headers)).rstrip()]
    for row in rows:
        lines.append("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
    sys.stdout.write("\n".join(lines) + "\n")
    return 0


def _cmd_revoke(ns: argparse.Namespace) -> int:
    key_id = ns.key_id
    if apikeys.revoke_key(_home(), key_id):
        sys.stdout.write(f"revoked {key_id}\n")
        return 0
    sys.stderr.write(f"no key with id {key_id}\n")
    return 1


def _cmd_set_role(ns: argparse.Namespace) -> int:
    role = None if ns.role == "none" else ns.role
    if apikeys.set_role(_home(), ns.key_id, role):
        sys.stdout.write(f"{ns.key_id}: role={'none' if role is None else role}\n")
        return 0
    sys.stderr.write(f"no key with id {ns.key_id}\n")
    return 1


def _cmd_tier(_ns: argparse.Namespace) -> int:
    tier, ready, detail = apikeys.tier_status(_home())
    sys.stdout.write(f"tier: {tier}\n")
    sys.stdout.write(f"ready: {'yes' if ready else 'no'}\n")
    sys.stdout.write(detail + "\n")
    return 0 if ready else 1


_HANDLERS = {
    "create": _cmd_create,
    "list": _cmd_list,
    "revoke": _cmd_revoke,
    "set-role": _cmd_set_role,
    "tier": _cmd_tier,
}


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        ns = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse prints its own message to stderr; hand the exit code back so
        # an in-process caller sees an int rather than a raised SystemExit.
        return exc.code if isinstance(exc.code, int) else 2
    command = getattr(ns, "command", None)
    if not command:
        parser.print_usage(sys.stderr)
        sys.stderr.write("mini-ork apikeys: a subcommand is required\n")
        return 2
    try:
        return _HANDLERS[command](ns)
    except (apikeys.ApiKeyConfigError, ValueError) as exc:
        sys.stderr.write(str(exc) + "\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
