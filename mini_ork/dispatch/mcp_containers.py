"""Containerized execution for stdio MCP servers.

A registry entry may carry a ``container`` block instead of a ``command``. It is
translated, at grant time, into a hardened ``docker run`` / ``podman run`` argv
so the server sees only the mounts the operator granted — not ``~/.ssh``, the
vault, or the operator's whole filesystem. The translation lives here and is
called from :func:`mini_ork.dispatch.mcp_registry.normalize_entry`, which is the
single chokepoint node dispatch, ``mcp launch`` and ``mcp test``/``mcp scan`` all
funnel through.

Two knobs live in ``<home>/config/mcp-containers.yaml``: the runtime
(``auto|docker|podman``) and the tier (``simple|secure``). A missing file means
the simple tier with runtime auto-detection. A file that exists but cannot be
honoured — bad YAML, an unknown key, an invalid value — raises rather than
degrading to a permissive default: an operator who configured ``secure`` must
never discover it was ignored.

The security invariant is that an env *value* never appears in the argv. Only
the name is passed with ``-e NAME``; the value stays in the entry's ``env``, is
handed to the runtime process by the agent CLI, and copied into the container by
``-e``. A leaked value in argv is visible in ``ps`` and in every process table on
the host, which is exactly the exposure the container is meant to close.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import yaml

from .mcp_registry import McpRegistryError

#: Keys a ``container`` block may carry. Anything else is a typo, not a feature.
_CONTAINER_KEYS = frozenset(
    {"image", "network", "mounts", "memory", "cpus", "user", "args"}
)

#: Keys ``mcp-containers.yaml`` may carry.
_CONFIG_KEYS = frozenset({"runtime", "tier"})

_RUNTIMES = ("auto", "docker", "podman")
_TIERS = ("simple", "secure")

#: Image references the secure tier accepts: ``<name>@sha256:<64 hex>``.
_PINNED_IMAGE = re.compile(r"^[^\s@]+@sha256:[0-9a-fA-F]{64}$")

#: Path fragments a secure-tier mount source may never contain. Checked against
#: the *resolved* path, so a symlink pointing at one of them is refused too.
_DANGEROUS_FRAGMENTS = (".ssh", ".aws", ".gnupg", ".config/gcloud")

#: Characters that would be read as a field separator by docker's CSV-ish
#: ``--mount`` value (comma, quoting) or split the argv (newline).
_MOUNT_FIELD_FORBIDDEN = (",", '"', "'", "\n", "\r")

_DEFAULT_MEMORY = "512m"
_DEFAULT_CPUS = "1"
_SECURE_DEFAULT_USER = "65534:65534"


@dataclass(frozen=True)
class ContainerSettings:
    """``<home>/config/mcp-containers.yaml``, or its defaults."""

    runtime: str = "auto"
    tier: str = "simple"


def config_path(environ: Mapping[str, str] | None = None) -> Path:
    """``<home>/config/mcp-containers.yaml`` beside the MCP registry.

    The home fallback must match ``mcp_registry.operator_registry_path`` exactly
    (``MINI_ORK_HOME``, else ``.mini-ork``): the tier file and the registry it
    governs must never resolve to different directories.
    """
    e = os.environ if environ is None else environ
    home = str(e.get("MINI_ORK_HOME") or ".mini-ork").strip()
    return Path(home) / "config" / "mcp-containers.yaml"


def load_settings(environ: Mapping[str, str] | None = None) -> ContainerSettings:
    """Parse the container config, failing closed on anything unrecognised.

    A missing file is the documented default (simple tier, runtime auto). A file
    that exists is a promise to the operator: bad YAML, a non-object body, an
    unknown key, or an out-of-range value raises instead of silently loading a
    weaker profile.
    """
    path = config_path(environ)
    if not path.is_file():
        return ContainerSettings()
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise McpRegistryError(f"cannot read container config {path}: {exc}") from exc
    if document is None:
        return ContainerSettings()
    if not isinstance(document, Mapping):
        raise McpRegistryError(f"{path}: top level must be a mapping")
    unknown = set(map(str, document)) - _CONFIG_KEYS
    if unknown:
        raise McpRegistryError(
            f"{path}: unknown key(s) {', '.join(sorted(map(str, unknown)))}; "
            "only 'runtime' and 'tier' are recognised"
        )
    runtime = str(document.get("runtime") or "auto").strip().lower()
    if runtime not in _RUNTIMES:
        raise McpRegistryError(
            f"{path}: runtime must be one of {', '.join(_RUNTIMES)}, got {runtime!r}"
        )
    tier = str(document.get("tier") or "simple").strip().lower()
    if tier not in _TIERS:
        raise McpRegistryError(
            f"{path}: tier must be one of {', '.join(_TIERS)}, got {tier!r}"
        )
    return ContainerSettings(runtime=runtime, tier=tier)


def resolve_runtime(settings: ContainerSettings) -> str:
    """The runtime binary on ``PATH``, or an error naming both candidates.

    There is deliberately no host-spawn fallback: an operator who granted a
    container gets a container or a loud failure, never a process that quietly
    sees the whole host filesystem.
    """
    candidates = ("docker", "podman") if settings.runtime == "auto" else (settings.runtime,)
    for name in candidates:
        found = shutil.which(name)
        if found:
            return found
    raise McpRegistryError(
        "no container runtime found on PATH: install docker or podman (a "
        "container MCP server is never run as an unisolated host process)"
    )


def _is_pinned(image: str) -> bool:
    return bool(_PINNED_IMAGE.match(image))


def _is_root_user(user: str) -> bool:
    """True for ``0``, ``root``, ``0:0``, ``root:root``, ``00`` — the uid part.

    ``USER[:GROUP]`` is the docker syntax, so only the part before ``:`` decides
    which user the process runs as. Matching the whole string let ``0:0`` through
    as a container running as uid 0.
    """
    uid = user.split(":", 1)[0].strip().lower()
    return uid == "root" or (uid.isdigit() and int(uid) == 0)


def _mini_ork_homes(environ: Mapping[str, str]) -> list[Path]:
    """Directories whose contents are engine-owned, resolved for comparison.

    Both ``MINI_ORK_HOME`` (run state, vault, node configs) and
    ``MINI_ORK_ROOT`` (the engine checkout ``bin/mini-ork`` points at, which may
    contain the home) are protected; the docs and the example config name both
    so the refusal is never a surprise.
    """
    raw = [
        str(environ.get(key) or "").strip()
        for key in ("MINI_ORK_HOME", "MINI_ORK_ROOT")
    ]
    if not any(raw):
        # The same documented default ``operator_registry_path`` uses — the
        # refusal must not be skipped just because neither variable is set.
        raw = [".mini-ork"]
    return [Path(value).expanduser().resolve(strict=False) for value in raw if value]


def _refuse_dangerous_source(name: str, src: Path, environ: Mapping[str, str]) -> None:
    """Refuse a secure-tier mount that exposes secrets or the engine home.

    Every check runs on the *resolved* path (``strict=True``): a symlink into
    ``~/.ssh``, ``~/proj/..`` (the home itself), or a mount of an ancestor that
    contains a protected directory is refused exactly like a literal spelling
    of it. String comparison alone would accept all three.
    """
    try:
        resolved = src.resolve(strict=True)
    except OSError as exc:
        raise McpRegistryError(
            f"mcp server {name!r}: mount src {src} cannot be resolved: {exc}"
        ) from exc
    text = str(resolved)
    if resolved == Path("/"):
        raise McpRegistryError(
            f"mcp server {name!r}: secure tier refuses a mount of '/'; "
            "grant the narrowest directory the server needs"
        )
    user_home = Path(os.path.expanduser("~")).resolve(strict=False)
    if resolved == user_home or user_home.is_relative_to(resolved):
        raise McpRegistryError(
            f"mcp server {name!r}: secure tier refuses a mount of the home "
            f"directory or of an ancestor of it: {text!r}"
        )
    for fragment in _DANGEROUS_FRAGMENTS:
        if fragment in text:
            raise McpRegistryError(
                f"mcp server {name!r}: secure tier refuses a mount containing "
                f"{fragment!r}: {text!r}"
            )
    protected = [user_home / ".ssh", user_home / ".aws", user_home / ".gnupg"]
    protected.append(user_home / ".config" / "gcloud")
    protected.extend(_mini_ork_homes(environ))
    for guarded in protected:
        # Equal to, inside, or an ancestor of a protected directory: mounting
        # ``/`` of a tree that contains ``.ssh`` exposes it just the same.
        if (
            resolved == guarded
            or resolved.is_relative_to(guarded)
            or guarded.is_relative_to(resolved)
        ):
            raise McpRegistryError(
                f"mcp server {name!r}: secure tier refuses a mount of, inside, "
                f"or above {str(guarded)!r}: {text!r}"
            )


def _validate_mount_field(name: str, field: str, value: str) -> None:
    """Refuse a ``--mount`` field that docker would read as another field.

    The value is one argv token, but docker parses it as a comma-separated
    ``key=value`` list. A ``dst`` of ``/x,src=<home>`` would therefore smuggle a
    second ``src=`` past every source check (docker keeps the last one), so a
    comma (or a quote, which its parser honours) is an error, not a path.
    """
    for char in _MOUNT_FIELD_FORBIDDEN:
        if char in value:
            raise McpRegistryError(
                f"mcp server {name!r}: mount {field} {value!r} contains {char!r}, "
                "which docker would read as another --mount field"
            )


def _render_mount(
    name: str,
    mount: object,
    settings: ContainerSettings,
    environ: Mapping[str, str],
) -> str:
    if not isinstance(mount, Mapping):
        raise McpRegistryError(f"mcp server {name!r}: each mount must be a mapping")
    unknown = set(map(str, mount)) - {"src", "dst", "readonly"}
    if unknown:
        raise McpRegistryError(
            f"mcp server {name!r}: unknown mount key(s) "
            f"{', '.join(sorted(map(str, unknown)))}; only src, dst and readonly "
            "are recognised"
        )
    raw_src = str(mount.get("src") or "").strip()
    if not raw_src:
        raise McpRegistryError(f"mcp server {name!r}: each mount needs a src")
    src = Path(raw_src).expanduser()
    _validate_mount_field(name, "src", str(src))
    if not src.is_absolute():
        raise McpRegistryError(
            f"mcp server {name!r}: mount src {raw_src!r} must be an absolute path"
        )
    if not src.exists():
        raise McpRegistryError(
            f"mcp server {name!r}: mount src {src} does not exist"
        )
    dst = str(mount.get("dst") or "").strip()
    if not dst:
        raise McpRegistryError(f"mcp server {name!r}: each mount needs a dst")
    _validate_mount_field(name, "dst", dst)
    if not dst.startswith("/"):
        raise McpRegistryError(
            f"mcp server {name!r}: mount dst {dst!r} must be an absolute path"
        )
    readonly = mount.get("readonly", True)
    if not isinstance(readonly, bool):
        raise McpRegistryError(
            f"mcp server {name!r}: mount readonly must be true or false"
        )
    if settings.tier == "secure":
        if not readonly:
            raise McpRegistryError(
                f"mcp server {name!r}: secure tier refuses a writable mount of {src}"
            )
        _refuse_dangerous_source(name, src, environ)
    rendered = f"type=bind,src={src},dst={dst}"
    if readonly:
        rendered += ",readonly"
    return rendered


def _container_args(
    name: str,
    container: Mapping[str, object],
    env_block: object,
    settings: ContainerSettings,
    environ: Mapping[str, str],
) -> tuple[str, list[str]]:
    """Validate a ``container`` block and return ``(runtime, argv)``."""
    unknown = set(map(str, container)) - _CONTAINER_KEYS
    if unknown:
        raise McpRegistryError(
            f"mcp server {name!r}: unknown container key(s) "
            f"{', '.join(sorted(map(str, unknown)))}; only "
            f"{', '.join(sorted(_CONTAINER_KEYS))} are recognised"
        )

    image = str(container.get("image") or "").strip()
    if not image:
        raise McpRegistryError(f"mcp server {name!r}: container.image is required")
    if image.startswith("-"):
        # The image is the first argv token after the run flags; a leading '-'
        # would be parsed as another docker flag (``-v /:/host``, ``--privileged``)
        # and undo the hardened profile in either tier.
        raise McpRegistryError(
            f"mcp server {name!r}: container.image {image!r} must not begin with "
            "'-', which docker would read as a flag"
        )

    network = str(container.get("network") or "none").strip().lower()
    if network not in {"none", "bridge"}:
        raise McpRegistryError(
            f"mcp server {name!r}: container.network must be 'none' or 'bridge', "
            f"got {network!r}"
        )

    memory = str(container.get("memory") or _DEFAULT_MEMORY).strip()
    cpus = str(container.get("cpus") or _DEFAULT_CPUS).strip()

    raw_args = container.get("args") or []
    if not isinstance(raw_args, list):
        raise McpRegistryError(f"mcp server {name!r}: container.args must be a list")
    image_args = [str(arg) for arg in raw_args]

    raw_mounts = container.get("mounts") or []
    if not isinstance(raw_mounts, list):
        raise McpRegistryError(f"mcp server {name!r}: container.mounts must be a list")

    raw_user = container.get("user")
    user = None if raw_user is None else str(raw_user).strip()
    if settings.tier == "secure":
        if user and _is_root_user(user):
            raise McpRegistryError(
                f"mcp server {name!r}: secure tier refuses to run as root "
                f"({user!r}); leave user unset for {_SECURE_DEFAULT_USER}"
            )
        if not _is_pinned(image):
            raise McpRegistryError(
                f"mcp server {name!r}: secure tier requires a digest-pinned image "
                "(<name>@sha256:<64 hex>), got "
                f"{image!r}"
            )
        if not user:
            user = _SECURE_DEFAULT_USER
    elif not _is_pinned(image):
        sys.stderr.write(
            f"[mcp] warning: mcp server {name!r} uses image {image!r} without a "
            "sha256 pin; the secure tier refuses unpinned images\n"
        )

    rendered_mounts = [
        _render_mount(name, mount, settings, environ) for mount in raw_mounts
    ]

    argv = [
        "run", "--rm", "-i", "--init",
        "--network", network,
        "--read-only",
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--pids-limit", "256",
        "--memory", memory,
        "--cpus", cpus,
    ]
    if user:
        argv.extend(["--user", user])
    if isinstance(env_block, Mapping):
        # Names only: the value is copied in by the runtime from the process
        # environment, never spelled out on a command line visible to `ps`.
        for key in env_block:
            argv.extend(["-e", str(key)])
    for rendered in rendered_mounts:
        argv.extend(["--mount", rendered])
    argv.append(image)
    argv.extend(image_args)
    return resolve_runtime(settings), argv


def container_entry(
    name: str, entry: Mapping[str, object], environ: Mapping[str, str] | None = None
) -> dict[str, object]:
    """Translate a registry entry carrying ``container`` into a stdio entry."""
    e = os.environ if environ is None else environ
    container = entry.get("container")
    if not isinstance(container, Mapping):
        raise McpRegistryError(
            f"mcp server {name!r}: 'container' must be a mapping"
        )
    settings = load_settings(e)
    command, argv = _container_args(name, container, entry.get("env"), settings, e)
    normalized: dict[str, object] = {"command": command, "args": argv}
    env_block = entry.get("env")
    if isinstance(env_block, Mapping) and env_block:
        # The values are already placeholder-expanded by resolve_grant; they
        # ride in the entry env and reach the runtime process, not the argv.
        normalized["env"] = dict(env_block)
    return normalized
