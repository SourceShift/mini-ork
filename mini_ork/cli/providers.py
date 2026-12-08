"""Secure, workflow-aware setup and status checks for provider lenses.

This command is deliberately metadata-only: users can determine exactly which
credentials a recipe needs without loading or printing their values. Values
arrive through hidden terminal input or standard input, then enter the strict
owner-only local store used by the native dispatcher.

Two verbs answer "which lane does which role, and how do I change it":
``roles`` prints the effective role → lane map and ``use`` retargets roles in
the per-user overlay. Both read the SAME files the dispatcher reads (the team
template merged with the per-user overlay) through ``agents_config``, so the
map this command prints is the map the next dispatch will run.
"""

from __future__ import annotations

import getpass
import json
import os
import sys
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path

import yaml

from mini_ork.dispatch import agents_config
from mini_ork.dispatch.providers import (
    LaneHealth,
    lane_health,
    required_secret_envs,
    resolve_provider,
)
from mini_ork.dispatch.secrets import (
    SecretStoreError,
    read_secret_exports,
    secret_store_path,
    write_secret_exports,
)


_USAGE = """Usage:
  mini-ork providers status [--workflow <workflow.yaml>] [<lane> ...]
  mini-ork providers configure [--workflow <workflow.yaml>] [--replace] [--from-stdin] [<lane> ...]
  mini-ork providers conform [--json] [--timeout <seconds>] <lane> ...
  mini-ork providers roles [--json] [--home <dir>]
  mini-ork providers use <lane> [--role <role> ...] [--json] [--home <dir>]

`status` reports only credential presence and source. `configure` reads values
from a hidden terminal prompt, or NAME=value lines on standard input.
`conform` runs one real dispatch per lane through its harness and checks the
dispatch contract (cwd, tools, JSON reply, usage, read-only); it costs a small
call per lane. Exit 0 when every lane conforms, 1 otherwise.
`roles` prints the effective role → lane map (team template merged with the
per-user overlay); `use <lane>` points roles at a lane in that overlay.
"""


def _agents_path(root: str | Path) -> Path:
    home = Path(os.environ.get("MINI_ORK_HOME") or ".mini-ork")
    local = home / "config" / "agents.yaml"
    return local if local.is_file() else Path(root) / "config" / "agents.yaml"


def _load_lane_mapping(root: str | Path) -> Mapping[str, str]:
    path = _agents_path(root)
    if not path.is_file():
        return {}
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"invalid agents configuration {path}: {exc}") from exc
    lanes = document.get("lanes") or {}
    if not isinstance(lanes, Mapping):
        raise ValueError(f"invalid agents configuration {path}: 'lanes' must be a mapping")
    return {str(name): str(model) for name, model in lanes.items() if str(model)}


def workflow_lanes(path: str | Path) -> tuple[str, ...]:
    """Read distinct model_lane values from workflow nodes in declaration order."""
    workflow = Path(path)
    try:
        document = yaml.safe_load(workflow.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"invalid workflow {workflow}: {exc}") from exc
    nodes = document.get("nodes") or []
    if not isinstance(nodes, list):
        raise ValueError(f"invalid workflow {workflow}: 'nodes' must be a list")
    lanes: list[str] = []
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        lane = str(node.get("model_lane") or "").strip()
        if lane and lane not in lanes:
            lanes.append(lane)
    return tuple(lanes)


def resolve_models(lanes: Iterable[str], *, root: str | Path) -> tuple[tuple[str, str], ...]:
    """Resolve requested/workflow aliases to provider model names."""
    mapping = _load_lane_mapping(root)
    pairs: list[tuple[str, str]] = []
    for lane in lanes:
        name = str(lane).strip()
        if not name:
            continue
        pair = (name, mapping.get(name, name))
        if pair not in pairs:
            pairs.append(pair)
    return tuple(pairs)


def _parse_args(argv: list[str]) -> tuple[str, str, bool, bool, list[str]]:
    if not argv or argv[0] in {"--help", "-h"}:
        return "help", "", False, False, []
    action = argv.pop(0)
    if action not in {"status", "configure"}:
        raise ValueError(f"unknown providers action: {action}")
    workflow = ""
    replace = False
    from_stdin = False
    lanes: list[str] = []
    while argv:
        item = argv.pop(0)
        if item == "--workflow":
            if not argv:
                raise ValueError("--workflow requires <workflow.yaml>")
            workflow = argv.pop(0)
        elif item.startswith("--workflow="):
            workflow = item.split("=", 1)[1]
        elif item == "--replace":
            replace = True
        elif item == "--from-stdin":
            from_stdin = True
        elif item.startswith("-"):
            raise ValueError(f"unknown providers option: {item}")
        else:
            lanes.append(item)
    if action == "status" and (replace or from_stdin):
        raise ValueError(f"{action} does not accept --replace or --from-stdin")
    return action, workflow, replace, from_stdin, lanes


def _requested_models(lanes: list[str], workflow: str, *, root: str | Path) -> tuple[tuple[str, str], ...]:
    if workflow:
        workflow_path = Path(workflow)
        if not workflow_path.is_file():
            raise ValueError(f"workflow not found: {workflow_path}")
        lanes = [*lanes, *workflow_lanes(workflow_path)]
    if not lanes:
        raise ValueError("provide one or more lanes, or --workflow <workflow.yaml>")
    return resolve_models(lanes, root=root)


def _credential_status(
    model: str,
    *,
    root: str | Path,
    stored: Mapping[str, str],
) -> tuple[tuple[str, str, str], LaneHealth]:
    required = required_secret_envs(model, root)
    health_env = {**stored, **os.environ}
    health = lane_health(model, root, environment=health_env)
    if not required:
        return (("-", "not required", ""),), health
    rows: list[tuple[str, str, str]] = []
    for name in required:
        if os.environ.get(name):
            rows.append((name, "configured", "shell"))
        elif stored.get(name):
            rows.append((name, "configured", "local store"))
        else:
            rows.append((name, "missing", ""))
    return tuple(rows), health


def _open_fuses(lane: str) -> str:
    """The lane's open fuse categories, comma-joined ("" when none).

    A fused lane is the one unhealthy state no credential check can see: the key
    is present and the endpoint answers, yet every dispatch on that lane fails
    the same way. It is the state codex sat in for a day while this command
    reported it configured (2026-10-12).
    """
    from mini_ork.context import context_env
    from mini_ork.dispatch.llm_dispatch import check_lane_fuse, fuse_categories

    db = context_env("MINI_ORK_DB") or os.path.join(
        context_env("MINI_ORK_HOME") or ".mini-ork", "state.db")
    return ",".join(
        category for category, strikes in fuse_categories()
        if check_lane_fuse(db, lane, category, strikes=strikes))


def _print_status(models: tuple[tuple[str, str], ...], root: str | Path) -> int:
    store = secret_store_path()
    stored = read_secret_exports(store)
    print("=== mini-ork providers ===")
    print(f"Secret store: {store.resolve()} ({'present' if store.exists() else 'not created'})")
    print("Lane                 Model        Credential             Status")
    exit_code = 0
    for lane, model in models:
        try:
            rows, health = _credential_status(model, root=root, stored=stored)
        except (FileNotFoundError, ValueError, OSError) as exc:
            print(f"{lane:<20} {model:<12} {'-':<22} unavailable: {exc}")
            exit_code = 2
            continue
        for index, (credential, status, source) in enumerate(rows):
            label = lane if index == 0 else ""
            display_model = model if index == 0 else ""
            detail = f"{status} ({source})" if source else status
            print(f"{label:<20} {display_model:<12} {credential:<22} {detail}")
            if status == "missing":
                exit_code = 2
        if not health.ok and not any(status == "missing" for _, status, _ in rows):
            print(f"{'':<20} {'':<12} {'health':<22} {health.reason}")
            exit_code = 2
        fuses = _open_fuses(lane)
        if fuses:
            print(f"{'':<20} {'':<12} {'fuse':<22} OPEN ({fuses}) — dispatches "
                  f"skip this lane until the window expires")
            exit_code = 2
    return exit_code


def _stdin_updates() -> dict[str, str]:
    updates: dict[str, str] = {}
    for number, line in enumerate(sys.stdin.read().splitlines(), start=1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if "=" not in line:
            raise ValueError(f"stdin line {number} must be NAME=value")
        name, value = line.split("=", 1)
        updates[name.strip()] = value
    return updates


def _configure(
    models: tuple[tuple[str, str], ...], *, root: str | Path, replace: bool, from_stdin: bool
) -> int:
    store = secret_store_path()
    stored = read_secret_exports(store)
    required: list[str] = []
    for _lane, model in models:
        for name in required_secret_envs(model, root):
            if name not in required:
                required.append(name)
    updates = _stdin_updates() if from_stdin else {}
    missing_input = [name for name in updates if name not in required]
    if missing_input:
        raise ValueError(
            f"stdin contains credentials not needed by selected lanes: {', '.join(missing_input)}"
        )
    if from_stdin and not replace:
        existing_input = [name for name in updates if name in os.environ or name in stored]
        if existing_input:
            raise ValueError(
                "refusing to replace existing credentials without --replace: " + ", ".join(existing_input)
            )
    for name in required:
        if name in os.environ and not replace:
            continue
        if name in stored and not replace:
            continue
        if from_stdin:
            continue
        try:
            value = getpass.getpass(f"{name} (leave blank to skip): ")
        except EOFError as exc:
            raise ValueError("hidden prompt is unavailable; use --from-stdin with NAME=value input") from exc
        if value:
            updates[name] = value
    selected = {name: updates[name] for name in required if updates.get(name)}
    if selected:
        write_secret_exports(selected, store)
        print(f"Configured {len(selected)} credential(s) in {store.resolve()}.")
    else:
        print("No credentials changed.")
    return _print_status(models, root)


def _state_db() -> str | None:
    db = os.environ.get("MINI_ORK_DB") or str(
        Path(os.environ.get("MINI_ORK_HOME") or ".mini-ork") / "state.db")
    return db if os.path.isfile(db) else None


def _conform_main(argv: list[str], root: Path) -> int:
    from mini_ork.dispatch import conformance

    as_json = False
    timeout_s = 180.0
    lanes: list[str] = []
    while argv:
        item = argv.pop(0)
        if item == "--json":
            as_json = True
        elif item == "--timeout":
            if not argv:
                raise ValueError("--timeout requires <seconds>")
            timeout_s = float(argv.pop(0))
        elif item.startswith("-"):
            raise ValueError(f"unknown conform option: {item}")
        else:
            lanes.append(item)
    if not lanes:
        raise ValueError("conform needs one or more lanes")
    db = _state_db()
    models = list(dict.fromkeys(model for _, model in resolve_models(lanes, root=root)))
    verdicts = [conformance.probe(m, root=root, db=db, timeout_s=timeout_s) for m in models]
    if as_json:
        print(json.dumps(verdicts, indent=2, sort_keys=True))
    else:
        for v in verdicts:
            harness = v["harness"]
            status = "PASS" if v["ok"] else "FAIL " + ",".join(v["failures"])
            print(f"{v['lane']:<16} {harness.get('harness', '?'):<22} "
                  f"{harness.get('version') or '-':<28} {status}")
            if v["error"] and not v["ok"]:
                print(f"{'':<16} error: {v['error']}")
        if db is None:
            print("(no state db found: verdicts were not recorded)")
    return 0 if all(v["ok"] for v in verdicts) else 1


# ---------------------------------------------------------------------------
# roles / use — which lane performs which role
# ---------------------------------------------------------------------------

# The roles a caller gets when it names none: the two that write the code.
_ROLE_DEFAULTS: tuple[str, ...] = ("implementer", "worker")


def _home_dir(home: str | None) -> Path:
    """``--home`` wins; else ``$MINI_ORK_HOME``; else ``.mini-ork``.

    The same precedence ``agents_config`` uses, so the CLI and the loader can
    never disagree about which home they mean.
    """
    if home is not None:
        return Path(home)
    return Path(os.environ.get("MINI_ORK_HOME") or ".mini-ork")


def _parse_roles_args(argv: list[str]) -> tuple[bool, str | None]:
    """``roles [--json] [--home DIR]`` → ``(as_json, home)``."""
    as_json = False
    home: str | None = None
    while argv:
        item = argv.pop(0)
        if item == "--json":
            as_json = True
        elif item == "--home":
            if not argv:
                raise ValueError("--home requires <dir>")
            home = argv.pop(0)
        elif item.startswith("--home="):
            home = item.split("=", 1)[1]
        else:
            raise ValueError(f"unknown roles option: {item}")
    return as_json, home


def _parse_use_args(argv: list[str]) -> tuple[str, list[str], bool, str | None]:
    """``use LANE [--role ROLE ...] [--json] [--home DIR]``.

    ``--role`` may repeat; with no ``--role`` the two code-writing roles are
    the ones that move.
    """
    if not argv:
        raise ValueError("use needs a lane")
    lane = argv.pop(0)
    roles: list[str] = []
    as_json = False
    home: str | None = None
    while argv:
        item = argv.pop(0)
        if item == "--role":
            if not argv:
                raise ValueError("--role requires <role>")
            roles.append(argv.pop(0))
        elif item.startswith("--role="):
            roles.append(item.split("=", 1)[1])
        elif item == "--json":
            as_json = True
        elif item == "--home":
            if not argv:
                raise ValueError("--home requires <dir>")
            home = argv.pop(0)
        elif item.startswith("--home="):
            home = item.split("=", 1)[1]
        else:
            raise ValueError(f"unknown use option: {item}")
    if not roles:
        roles = list(_ROLE_DEFAULTS)
    return lane, roles, as_json, home


def _effective_lanes(
    home: str | None, root: str | Path
) -> tuple[dict[str, str], str | None]:
    """The effective role → lane map, and the overlay path behind it.

    The map is the team template merged with the per-user overlay — the SAME
    merge ``agents_config`` performs for every dispatch, so ``roles`` cannot
    disagree with what a node will actually run. A malformed overlay raises
    the loader's own error (exit 2), never a silent empty map.
    """
    overlay = agents_config.personal_path(home=home)
    template = agents_config.template_path(home=home, root=str(root))
    base = (
        agents_config._load_yaml(template, "agents.yaml template")
        if Path(template).is_file()
        else {}
    )
    over = agents_config._load_yaml(overlay) if overlay else {}
    merged = agents_config.merge(base, over)
    lanes = merged.get("lanes") or {}
    if not isinstance(lanes, Mapping):
        raise ValueError(f"invalid agents configuration {template}: 'lanes' must be a mapping")
    return (
        {str(role): str(lane) for role, lane in lanes.items() if isinstance(lane, str) and lane},
        overlay,
    )


def _use_target(home: str | None) -> Path:
    """Where ``use`` writes: ``$MINI_ORK_AGENTS`` when set, else the home's
    per-user overlay (``<home>/config/agents.local.yaml``).

    The env var must already exist — the rule ``agents_config.personal_path``
    enforces, so a typo can never silently retarget the write at the team
    template. The home overlay is created (with its parent directory) when it
    is missing.
    """
    env_path = os.environ.get("MINI_ORK_AGENTS")
    if env_path:
        agents_config.personal_path(home=home)  # raises when the file is missing
        return Path(env_path)
    return _home_dir(home) / "config" / "agents.local.yaml"


def _load_overlay(path: Path) -> dict:
    """The overlay document, or ``{}`` when there is no overlay yet."""
    if not path.is_file():
        return {}
    return agents_config._load_yaml(str(path))


def _write_overlay(path: Path, document: Mapping) -> None:
    """Write the overlay back: a temp file in the same directory, then
    ``os.replace`` — a reader never sees a half-written map.

    A new file is mode 0644; an existing file keeps the mode it had. Every
    unrelated key in the document is preserved by the caller.
    """
    body = yaml.safe_dump(dict(document), sort_keys=False)
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    handle, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(directory))
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(body)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _require_lane(lane: str, root: Path) -> None:
    """Fail closed on a lane the provider registry does not know.

    The lookup is ``resolve_provider`` — the same one ``status`` relies on —
    so a lane this command accepts is a lane a dispatch can run.
    """
    try:
        resolve_provider(lane, root)
    except ValueError as exc:
        if "unknown lane" in str(exc):
            raise ValueError(f"unknown lane '{lane}'") from exc
        raise


def _reviewer_family(
    home: str | None, root: Path, roles: Iterable[str]
) -> tuple[bool, str, str]:
    """``(same_family, reviewer_lane, family)`` for the effective reviewer.

    Read AFTER the write, from the merged template + overlay, so the note
    describes what the next dispatch will really run. ``same_family`` is
    False whenever the map names no reviewer (nothing to compare against).
    """
    lanes, _overlay = _effective_lanes(home, root)
    families = agents_config.lane_families({"lanes": lanes})
    reviewer = families.get("reviewer")
    if not reviewer:
        return False, "", ""
    chosen = next((families[role] for role in roles if role in families), None)
    if not chosen:
        return False, "", ""
    family = str(reviewer.get("family") or "")
    same = bool(family) and family == str(chosen.get("family") or "")
    return same, str(reviewer.get("lane") or ""), family


def _roles_main(argv: list[str], root: Path) -> int:
    """``mini-ork providers roles`` — print the effective role → lane map."""
    as_json, home = _parse_roles_args(argv)
    lanes, overlay = _effective_lanes(home, root)
    if as_json:
        print(json.dumps({"ok": True, "lanes": lanes, "overlay": overlay}, indent=2, sort_keys=True))
        return 0
    for role in sorted(lanes):
        print(f"{role}  {lanes[role]}")
    return 0


def _use_main(argv: list[str], root: Path) -> int:
    """``mini-ork providers use LANE`` — point roles at a lane."""
    lane, roles, as_json, home = _parse_use_args(argv)
    _require_lane(lane, root)
    target = _use_target(home)
    overlay = _load_overlay(target)
    current = overlay.get("lanes")
    if current is None:
        current = {}
    if not isinstance(current, Mapping):
        raise ValueError(f"invalid agents overlay {target}: 'lanes' must be a mapping")
    lanes = dict(current)
    for role in roles:
        lanes[role] = lane
    document = dict(overlay)
    document["lanes"] = lanes
    _write_overlay(target, document)

    same_family, reviewer, family = _reviewer_family(home, root, roles)
    if same_family:
        sys.stderr.write(
            f"note: reviewer {reviewer} is in the same model family ({family}) as {lane}\n"
        )
    if as_json:
        print(
            json.dumps(
                {
                    "ok": True,
                    "lane": lane,
                    "roles": list(roles),
                    "path": str(target),
                    "same_family_reviewer": same_family,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(f"{', '.join(roles)} → {lane} ({target})")
    return 0


def main(argv: list[str] | None = None, *, root: str | Path | None = None) -> int:
    """Run ``mini-ork providers`` without exposing credential material."""
    root_path = Path(root or os.environ.get("MINI_ORK_ROOT") or Path(__file__).resolve().parents[2])
    try:
        raw = list(sys.argv[1:] if argv is None else argv)
        if raw[:1] == ["conform"]:
            return _conform_main(raw[1:], root_path)
        if raw[:1] == ["roles"]:
            return _roles_main(raw[1:], root_path)
        if raw[:1] == ["use"]:
            return _use_main(raw[1:], root_path)
        action, workflow, replace, from_stdin, lanes = _parse_args(raw)
        if action == "help":
            sys.stdout.write(_USAGE)
            return 0
        models = _requested_models(lanes, workflow, root=root_path)
        if action == "status":
            return _print_status(models, root_path)
        return _configure(models, root=root_path, replace=replace, from_stdin=from_stdin)
    except (SecretStoreError, ValueError, OSError) as exc:
        sys.stderr.write(f"providers: {exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
