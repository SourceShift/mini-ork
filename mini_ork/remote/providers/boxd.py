"""Boxd node provider: one boxd Ubuntu microVM per run (or per node).

``provider: boxd`` in an environment profile makes ``--placement remote`` create
a boxd microVM for the run, boot the node-agent inside it and reach it through
boxd's HTTPS edge proxy. The boot sequence is shared by every sandbox cloud
(:mod:`mini_ork.remote.providers.sandbox_node`); this module is only the boxd
adapter.

boxd specifics:

* every machine is public at ``https://<name>.boxd.sh``; port 7091 needs a named
  subdomain proxy (``agent``), which skips bot protection. There is no platform
  auth on the URL — the node-agent's own bearer token is the lock, so the
  node-agent binds ``0.0.0.0`` and runs with ``--edge-tls`` (TLS is terminated
  at boxd's edge).
* idempotency key: ``mo.run`` (and ``mo.node``) as labels. Names stay reserved
  for a while after delete, so a spawned name carries a fresh random hex suffix
  and never doubles as the idempotency key.
* the SDK exchanges ``BOXD_API_KEY`` for a 1-hour token, rate-limited to 30
  exchanges/min/IP, so one client is cached per process per
  ``(sha256(api_key), base_url, region, org)``. The connection is
  environment-only (``BOXD_REGION``, ``BOXD_ORG``, ``BOXD_BASE_URL``) because
  ``create``, ``attach``, ``release`` and ``reap`` run in separate processes
  that only see the environment — see :func:`_connection`.
* exec timeouts RAISE and drop the partial output, so every command is wrapped
  in coreutils ``timeout``.

Ported from deer-flow's ``community/boxd_sandbox/`` (MIT, commit
``8e5a1202c32c960d29c47df92198f6ceacc6f8f8``); see ``THIRD_PARTY.md``.
``BOXD_API_KEY`` is read through the vault chain and fails closed.
"""
from __future__ import annotations

import hashlib
import secrets
import shlex
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from mini_ork.remote.providers.base import (
    ProviderUnavailableError,
    register_node_provider,
    resolve_provider_secret,
)
from mini_ork.remote.providers.sandbox_node import (
    LABEL_CREATED,
    LABEL_NODE,
    LABEL_PROVIDER,
    LABEL_RUN,
    LABEL_SANDBOX,
    BootOptions,
    SandboxNodeProvider,
    memory_gib,
    node_label,
    run_labels,
    sandbox_name,
    ttl_minutes_default,
)

__all__ = ["BoxdOptions", "BoxdProvider", "NAME"]

NAME = "boxd"
_KNOWN_REGIONS = ("fra", "nyc")
_ALLOWED_VCPUS = (1, 2, 4, 8)
_NAME_MAX = 56  # + "-" + 6 hex == 63, the platform name cap

# The connection knobs that used to be accepted inline as ``provider_options``.
# They are environment-only now; naming one fails closed pointing at the env var.
_REMOVED_INLINE_OPTIONS = {
    "region": "BOXD_REGION",
    "org": "BOXD_ORG",
    "base_url": "BOXD_BASE_URL",
}


@dataclass(frozen=True)
class BoxdOptions:
    """``provider_options`` keys (all optional): ``image``, ``snapshot``,
    ``ttl_s``, ``python``, ``bootstrap``, ``ready_timeout_s``.

    The connection is environment-only (``BOXD_REGION``, ``BOXD_ORG``,
    ``BOXD_BASE_URL``) — see :func:`_connection` — because ``create``,
    ``attach``, ``release`` and ``reap`` run in separate processes that only
    see the environment. Naming a connection knob in ``provider_options``
    fails closed naming the environment variable to set instead."""

    image: str = ""
    snapshot: str = ""
    ttl_s: int = 0
    vcpu: int | None = None
    disk: Any = None
    env: Mapping[str, str] = field(default_factory=dict)
    allow_domains: list[str] = field(default_factory=list)
    boot: BootOptions = field(default_factory=BootOptions)

    _KNOWN = frozenset({"image", "snapshot", "ttl_s", "python", "bootstrap",
                        "ready_timeout_s"})

    @classmethod
    def resolve(cls, profile: Any, env: Mapping[str, str]) -> "BoxdOptions":
        opts = dict(getattr(profile, "provider_options", None) or {})
        removed = sorted(set(opts) & set(_REMOVED_INLINE_OPTIONS))
        if removed:
            raise ProviderUnavailableError(
                "boxd: " + "; ".join(
                    f"provider_options.{key!r} is not supported — set "
                    f"{_REMOVED_INLINE_OPTIONS[key]} in the environment instead"
                    for key in removed))
        unknown = sorted(set(opts) - cls._KNOWN)
        if unknown:
            raise ProviderUnavailableError(
                f"boxd: unknown provider_options {unknown}; known: {sorted(cls._KNOWN)}")
        resources = dict(getattr(profile, "resources", None) or {})
        cpus = resources.get("cpus")
        if cpus in (None, ""):
            vcpu: int | None = None
        else:
            vcpu = int(cpus)
            if vcpu not in _ALLOWED_VCPUS:
                raise ProviderUnavailableError(
                    f"boxd: resources.cpus must be one of {', '.join(str(n) for n in _ALLOWED_VCPUS)} "
                    f"(got {cpus!r})")
        memory = memory_gib(resources.get("memory"), provider=NAME)
        if memory is not None and vcpu is not None and memory != vcpu * 4:
            raise ProviderUnavailableError(
                f"boxd: resources.memory must equal cpus x 4 GiB "
                f"(cpus={vcpu}, memory={memory} GiB); boxd fixes memory at 4/8/16/32 GiB")
        network = str(getattr(profile, "network", "") or "full")
        allow_domains = [str(d) for d in (getattr(profile, "allow_domains", None) or [])]
        if network == "allowlist" and not allow_domains:
            raise ProviderUnavailableError(
                "boxd: network: allowlist needs allow_domains (an empty list would "
                "block the LLM APIs and pip)")
        return cls(
            image=str(opts.get("image") or getattr(profile, "image", "") or ""),
            snapshot=str(opts.get("snapshot") or ""),
            ttl_s=int(opts.get("ttl_s") or ttl_minutes_default(env) * 60),
            vcpu=vcpu,
            disk=resources.get("disk"),
            env={str(k): str(v) for k, v in (getattr(profile, "env", None) or {}).items()},
            allow_domains=allow_domains if network == "allowlist" else [],
            boot=BootOptions.from_profile(profile, opts),
        )


# --- SDK seams ------------------------------------------------------------------


def _sdk() -> Any:
    try:
        import boxd  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ProviderUnavailableError(
            "boxd: the boxd SDK is not installed — pip install 'mini-ork[boxd]'") from exc
    return boxd


def _connection(env: Mapping[str, str]) -> tuple[str, str, str]:
    """The env-only connection settings (region, org, base_url) every verb uses.

    ``create``, ``attach``, ``release`` and ``reap`` run in separate processes
    that only see ``env``, so the region, org and base URL come from the
    environment alone — never a ``provider_options`` value, which would apply to
    ``create`` alone and leave the other verbs reaching the wrong region or
    server. The region is validated fail-closed; the client carries the region
    and base URL, and ``org`` is passed to ``create``/``list``/``get``.
    """
    region = str(env.get("BOXD_REGION") or "").strip()
    if region and region not in _KNOWN_REGIONS:
        raise ProviderUnavailableError(
            f"boxd: BOXD_REGION {region!r} is not a boxd region; known: "
            f"{', '.join(_KNOWN_REGIONS)}")
    org = str(env.get("BOXD_ORG") or "").strip()
    base_url = str(env.get("BOXD_BASE_URL") or "").strip()
    return region, org, base_url


def _client(env: Mapping[str, str]) -> Any:
    """One client per process per (key hash, base_url, region, org): the SDK's
    token exchange is rate-limited (30/min/IP), so a per-call client can 429 a
    whole run's node spawns."""
    region, org, base_url = _connection(env)
    key = resolve_provider_secret("BOXD_API_KEY", env, provider=NAME)
    cache_key = (hashlib.sha256(key.encode("utf-8")).hexdigest(), base_url,
                 region, org)
    if cache_key not in _clients:
        _clients[cache_key] = _sdk().Boxd(api_key=key, base_url=base_url or None,
                                          region=region or None)
    return _clients[cache_key]


_clients: dict[tuple[str, str, str, str], Any] = {}


def _is(exc: BaseException, *names: str) -> bool:
    return any(cls.__name__ in names for cls in type(exc).__mro__)


def _unavailable(action: str, exc: BaseException) -> ProviderUnavailableError:
    return ProviderUnavailableError(f"boxd: {action} failed: {type(exc).__name__}: {exc}")


def _to_boxd(labels: Mapping[str, str]) -> dict[str, str]:
    """mini-ork's dotted labels to boxd's hyphenated ones (``mo.run`` → ``mo-run``)."""
    return {str(k).replace(".", "-"): str(v) for k, v in labels.items()}


_FROM_BOXD = {
    "mo-sandbox": LABEL_SANDBOX,
    "mo-provider": LABEL_PROVIDER,
    "mo-run": LABEL_RUN,
    "mo-created": LABEL_CREATED,
    "mo-node": LABEL_NODE,
}


def _from_boxd(labels: Mapping[str, str]) -> dict[str, str]:
    """boxd's hyphenated labels back to the dotted keys the reaper keys on."""
    return {_FROM_BOXD.get(str(k), str(k)): str(v) for k, v in (labels or {}).items()}


def _boxd_name(run_id: str, node_id: str) -> str:
    """A spawn name that can never collide with a still-reserved old name."""
    return f"{sandbox_name(run_id, node_id)[:_NAME_MAX]}-{secrets.token_hex(3)}"


def _as_text(data: Any) -> str:
    if isinstance(data, bytes):
        return data.decode("utf-8", "replace")
    return "" if data is None else str(data)


# --- the adapter ------------------------------------------------------------------


class _BoxdMachine:
    """A boxd machine as :class:`~.sandbox_node.SandboxHandle`."""

    def __init__(self, client: Any, machine: Any) -> None:
        self._client = client
        self._machine = machine
        self.id = str(machine.id)
        self.name = str(getattr(machine, "name", "") or machine.id)
        self._home = ""

    @property
    def labels(self) -> dict[str, str]:
        return _from_boxd(getattr(self._machine, "labels", None) or {})

    def alive(self) -> bool:
        return "running" in str(getattr(self._machine, "status", "")).lower()

    def home(self) -> str:
        if not self._home:
            rc, out = self.run("printf %s \"$HOME\"", timeout=30)
            if rc != 0 or not out.strip():
                raise ProviderUnavailableError(f"boxd: cannot read $HOME in {self.id}: {out}")
            self._home = out.strip()
        return self._home

    def upload(self, data: bytes, path: str) -> None:
        try:
            self._client.machines.files.upload(self.id, path, data)
        except Exception as exc:  # noqa: BLE001
            raise _unavailable(f"upload {path}", exc) from exc

    def download(self, path: str) -> bytes:
        return bytes(self._client.machines.files.download(self.id, path))

    def run(self, command: str, *, timeout: int) -> tuple[int, str]:
        # boxd's exec RAISES on a timeout and loses the partial output, so wrap
        # every command in coreutils `timeout` (deer-flow does the same).
        cmd = ["bash", "-lc", f"timeout -k 5 {timeout} bash -lc {shlex.quote(command)}"]
        try:
            result = self._client.machines.exec(self.id, cmd, timeout=timeout + 30)
        except Exception as exc:  # noqa: BLE001
            if _is(exc, "BoxdError") and "timed out" in str(exc):
                return 124, f"timeout after {timeout}s"
            raise _unavailable("exec", exc) from exc
        return int(result.exit_code), f"{_as_text(result.stdout)}{_as_text(result.stderr)}"

    def start_background(self, command: str) -> None:
        rc, out = self.run(f"nohup bash -lc {shlex.quote(command)} "
                           f"</dev/null >/dev/null 2>&1 &", timeout=60)
        if rc != 0:
            raise ProviderUnavailableError(f"boxd: node-agent start exited {rc}: {out[-500:]}")

    def endpoint(self, port: int) -> tuple[str, dict[str, str]]:
        proxies = self._client.machines.proxies
        try:
            proxies.create(self.name, "agent", port)
        except Exception as exc:  # noqa: BLE001
            if not _is(exc, "ConflictError"):
                raise _unavailable("proxy create", exc) from exc
        for proxy in proxies.list(self.name):
            if getattr(proxy, "name", None) == "agent":
                return f"https://{proxy.domain}", {}
        raise ProviderUnavailableError(
            f"boxd: no 'agent' proxy for machine {self.name} (created one, then it vanished)")

    def delete(self, *, wait: bool) -> None:
        del wait  # the server-side delete timer is already set; delete is sync
        try:
            self._client.machines.delete(self.id)
        except Exception as exc:  # noqa: BLE001
            if _is(exc, "NotFoundError"):
                return
            raise _unavailable(f"machine delete {self.id}", exc) from exc


class BoxdProvider(SandboxNodeProvider):
    name = NAME
    kind = "boxd Ubuntu microVM per run"
    sdk_module = "boxd"
    credential_keys = ("BOXD_API_KEY",)
    node_bind = "0.0.0.0"

    def boot_options(self, profile: Any, env: Mapping[str, str]) -> BootOptions:
        return BoxdOptions.resolve(profile, env).boot

    def spawn_sandbox(self, *, run_id: str, profile: Any,
                      env: Mapping[str, str], node_id: str = "") -> _BoxdMachine:
        opts = BoxdOptions.resolve(profile, env)
        client = _client(env)
        _, org, _ = _connection(env)
        kwargs: dict[str, Any] = {
            "name": _boxd_name(run_id, node_id),
            "isolated": True,
            "labels": _to_boxd(run_labels(NAME, run_id, node_id)),
            "delete_after": opts.ttl_s,
            "env": dict(opts.env),
        }
        if org:
            kwargs["org"] = org
        if opts.image:
            kwargs["image"] = opts.image
        elif opts.snapshot:
            kwargs["from_snapshot"] = opts.snapshot
        if opts.vcpu is not None:
            kwargs["vcpu"] = opts.vcpu
        if opts.disk not in (None, ""):
            kwargs["disk"] = opts.disk
        try:
            machine = client.machines.create(**kwargs)
        except Exception as exc:  # noqa: BLE001
            raise _unavailable("machine create", exc) from exc
        try:
            client.machines.wait_until_ready(machine.id, timeout=opts.boot.ready_timeout_s)
            if opts.allow_domains:
                client.machines.set_egress_allow(machine.id, opts.allow_domains)
        except Exception as exc:  # noqa: BLE001
            # Any failure after create deletes the machine before re-raising.
            try:
                client.machines.delete(machine.id)
            except Exception:  # noqa: BLE001  # fallback-guard: allow: best-effort cleanup before re-raising the boot error; the server-side TTL and the sweep are the net
                pass
            raise _unavailable("machine boot", exc) from exc
        return _BoxdMachine(client, machine)

    def find_run_sandbox(self, *, run_id: str, env: Mapping[str, str],
                         node_id: str = "") -> _BoxdMachine | None:
        client = _client(env)
        _, org, _ = _connection(env)
        query = {LABEL_PROVIDER: NAME, LABEL_RUN: run_id[:63]}
        if node_id:
            query[LABEL_NODE] = node_label(node_id)
        list_kwargs: dict[str, Any] = {"labels": _to_boxd(query)}
        if org:
            list_kwargs["org"] = org
        try:
            machines = client.machines.list(**list_kwargs)
        except Exception as exc:  # noqa: BLE001
            raise _unavailable("machine list", exc) from exc
        for machine in machines:
            if str(getattr(machine, "status", "")).lower() not in ("deleted", "failed"):
                return _BoxdMachine(client, machine)
        return None

    def get_sandbox(self, handle: str, env: Mapping[str, str]) -> _BoxdMachine | None:
        client = _client(env)
        _, org, _ = _connection(env)
        try:
            if org:
                machine = client.machines.get(handle, org=org)
            else:
                machine = client.machines.get(handle)
        except Exception as exc:  # noqa: BLE001
            if _is(exc, "NotFoundError"):
                return None
            raise _unavailable(f"machine get {handle}", exc) from exc
        return _BoxdMachine(client, machine)

    def list_sandboxes(self, env: Mapping[str, str]) -> Iterable[_BoxdMachine]:
        client = _client(env)
        _, org, _ = _connection(env)
        query = _to_boxd({LABEL_SANDBOX: "1", LABEL_PROVIDER: NAME})
        list_kwargs: dict[str, Any] = {"labels": query}
        if org:
            list_kwargs["org"] = org
        return [_BoxdMachine(client, m) for m in client.machines.list(**list_kwargs)]


register_node_provider(NAME, BoxdProvider)
