"""BoxLite-backed ``Workspace`` — each agent in its own hardware-isolated micro-VM.

Runs each agent's commands inside its own [BoxLite](https://github.com/boxlite-ai/boxlite)
(Apache-2.0) box while bind-mounting the run's shared drive at a fixed in-VM
path, so every box in a run sees the same ``/workspace``. Satisfies the
``Workspace`` protocol from :mod:`mini_ork.runtime.sandbox` and registers itself
as ``boxlite`` at import.

Why BoxLite over the ``docker`` and ``microvm`` backends: it is a daemonless,
embeddable micro-VM runtime (Hypervisor.framework on macOS, KVM on Linux) that
runs any OCI image with no root and no background service, and it adds the two
things those peers lack — a **list API** (``list_info()``, so a leaked box can
actually be reaped by age) and **per-box egress control** (``allow_net``). It is
a natural third peer beside ``microvm`` (hardware isolation, no list API) and
``docker`` (list API via labels, but a shared kernel and no egress control).

Transport: the BoxLite **Python SDK** (``pip install boxlite``). Its methods are
async and box handles are **event-loop-affine** — a handle must only be awaited
on the loop that created it. The SDK's greenlet ``Sync*`` API is thread-affine
and refuses to run under a running event loop, so it is deliberately NOT used.
Because our ``Workspace`` seam is sync with separate ``up()``/``exec()``/
``down()`` calls, we hold ONE private asyncio loop on a daemon thread per
instance (created in ``up()``, closed in ``down()``) and drive every coroutine
through ``asyncio.run_coroutine_threadsafe(...).result(timeout)`` — the
event-loop bridge adapted from ByteDance deer-flow's BoxLite provider
(``backend/packages/harness/deerflow/community/boxlite/provider.py``, commit
``8e5a1202c32c960d29c47df92198f6ceacc6f8f8``); see THIRD_PARTY.md for the MIT
attribution.

The box is **cattle** (``down()`` stops + removes it); the shared drive is the
**pet** and is never destroyed here — only :meth:`SharedDrive.down` may remove
the mount source. The SDK is imported lazily (inside methods), so merely
importing this module to register the factory pulls in no pip dependency and
does no I/O — the same import-time contract as ``microvm`` and ``docker``.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import os
import shlex
import stat
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from mini_ork.runtime.backends._workspace_env import _container_env
from mini_ork.runtime.sandbox import register_workspace_backend

__all__ = ["BoxliteWorkspace", "register"]

NAME_PREFIX = "mo-bl-"
_DEFAULT_MOUNT = "/workspace"
_TIMEOUT_RC = 124  # conventional "killed by timeout" return code (GNU timeout)
_SPAWN_FAIL_RC = 127  # conventional "could not spawn the process" code (execve)
_BRIDGE_GRACE_S = 15.0  # headroom above the command timeout for the loop bridge


class _ExecWaitError(Exception):
    """``Execution.wait()`` raised — an SDK/VM fault, never a command result."""

    def __init__(self, exc: BaseException) -> None:
        self.exc = exc
        super().__init__(str(exc))


class _ExecSpawnError(Exception):
    """``box.exec()`` raised — the process never started (a spawn fault)."""

    def __init__(self, exc: BaseException) -> None:
        self.exc = exc
        super().__init__(str(exc))


class _LoopThread:
    """One private asyncio loop on a daemon thread — the async→sync seam.

    BoxLite handles are event-loop-affine, so every SDK await must run on the
    loop that created the handle. This class holds one such loop on a dedicated
    daemon thread and drives coroutines through
    ``asyncio.run_coroutine_threadsafe``, waiting up to ``timeout`` seconds — the
    deer-flow ``_EventLoopThread`` bridge (see the module docstring).
    """

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        loop = self._loop
        if loop is not None and not loop.is_closed():
            return loop
        self._ready.clear()
        loop = asyncio.new_event_loop()
        self._loop = loop
        thread = threading.Thread(
            target=self._body, args=(loop,), name="mo-boxlite-loop", daemon=True
        )
        self._thread = thread
        thread.start()
        self._ready.wait()  # the loop must be running before we submit to it
        return loop

    def _body(self, loop: asyncio.AbstractEventLoop) -> None:
        asyncio.set_event_loop(loop)
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:  # fallback-guard: allow: best-effort shutdown, never raise off the thread
                pass

    def run(self, factory: Any, *, timeout: float | None = None) -> Any:
        """Drive ``factory()`` (a zero-arg callable returning a coroutine) on the
        private loop and wait up to ``timeout`` seconds for its result.

        ``factory`` must be CALLED inside a coroutine already running on the
        loop: BoxLite's native (pyo3) async methods grab
        ``asyncio.get_running_loop()`` at CALL time, not at await time, so
        evaluating ``boxlite.Boxlite.default().create(...)`` as a plain argument
        — in the caller's thread, where no loop runs — raises
        ``RuntimeError: no running event loop``. Wrapping the call in ``_driver``
        defers it until the loop is live (the same trap and fix documented in
        :mod:`mini_ork.runtime.backends.microvm` ``_run``).

        On a bridge timeout the future is cancelled (so the loop does not keep
        running a stranded coroutine) and the builtin ``TimeoutError`` is
        re-raised — the caller maps that to the dispatch timeout contract.
        """
        loop = self._ensure_loop()

        async def _driver() -> Any:
            return await factory()

        future = asyncio.run_coroutine_threadsafe(_driver(), loop)
        try:
            return future.result(timeout)
        except (concurrent.futures.TimeoutError, TimeoutError):
            if not future.done():
                future.cancel()
            raise TimeoutError(f"boxlite bridge timed out after {timeout}s") from None

    def close(self) -> None:
        """Stop and close the loop. Idempotent; never raises (teardown seam)."""
        loop = self._loop
        thread = self._thread
        self._loop = None
        self._thread = None
        if loop is None:
            return
        try:
            loop.call_soon_threadsafe(loop.stop)
        except Exception:  # fallback-guard: allow: a closed loop has nothing to stop; teardown never raises
            pass
        if thread is not None and thread.is_alive():
            thread.join(5)
        try:
            loop.close()
        except Exception:  # fallback-guard: allow: a loop that refused to stop cleanly is abandoned, not a teardown failure
            pass


async def _drain(chunks: Any) -> str:
    """Drain one async iterator of stdout/stderr chunks into a single str."""
    parts: list[str] = []
    async for chunk in chunks:
        if isinstance(chunk, bytes):
            parts.append(chunk.decode("utf-8", errors="replace"))
        else:
            parts.append(str(chunk))
    return "".join(parts)


def _open_no_follow(root_real: str, rel: str, path: str) -> int:
    """Open ``rel`` beneath ``root_real`` without following any symlink.

    ``rel`` is the ALREADY-resolved path relative to ``root_real`` (it came
    from ``os.path.relpath(host_real, drive_real)``), so it contains no symlink
    at check time — but a process inside the VM may swap any component for a
    symlink after that check. Walking each component from a directory fd
    anchored at ``root_real`` with ``O_NOFOLLOW`` makes such a swap fail the
    open (``ELOOP``) instead of being followed off the drive; ``O_DIRECTORY``
    on the intermediate components refuses a swapped-in non-directory at open
    time too. The leaf is opened with ``O_NONBLOCK`` — a FIFO the VM created
    inside the drive would otherwise block the host until a writer appears —
    and then ``fstat``-ed: anything that is not a regular file is closed and
    rejected with ``ValueError`` naming ``path`` (the VM-facing path). Returns
    an open fd on the leaf — the caller reads and closes it.
    """
    dir_fd = os.open(
        root_real, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW
    )
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if parts:
        try:
            for i, part in enumerate(parts):
                flags = os.O_RDONLY | os.O_NOFOLLOW
                if i < len(parts) - 1:
                    flags |= getattr(os, "O_DIRECTORY", 0)
                else:
                    # The leaf may be a FIFO or device the VM wrote into the
                    # drive: open it non-blocking so get() can reject it instead
                    # of hanging the host until a writer appears.
                    flags |= os.O_NONBLOCK
                nxt = os.open(part, flags, dir_fd=dir_fd)
                os.close(dir_fd)
                dir_fd = nxt
        except BaseException:
            os.close(dir_fd)
            raise
    try:
        st = os.fstat(dir_fd)
    except BaseException:
        os.close(dir_fd)
        raise
    if not stat.S_ISREG(st.st_mode):
        os.close(dir_fd)
        raise ValueError(f"get() path {path!r} is not a regular file")
    return dir_fd


class BoxliteWorkspace:
    """A ``Workspace`` backed by one BoxLite box with a bound drive.

    The box stays alive between ``exec`` calls so a node can issue many commands
    against warm state; ``down()`` stops and removes it. ``drive_root`` (a host
    directory) is bind-mounted at ``mount_path`` so every box in a run shares one
    ``/workspace``.
    """

    def __init__(
        self,
        *,
        image: str,
        drive_root: str,
        mount_path: str = _DEFAULT_MOUNT,
        name: str | None = None,
        cpus: float | None = None,
        memory: int | None = None,
        network: str = "full",
        allow_net: Sequence[str] = (),
    ) -> None:
        if not image:
            raise ValueError("BoxliteWorkspace requires a non-empty image")
        if not drive_root:
            raise ValueError("BoxliteWorkspace requires a non-empty drive_root")
        if network not in ("full", "allowlist", "none"):
            raise ValueError(
                f"BoxliteWorkspace network must be one of full|allowlist|none, "
                f"got {network!r}"
            )
        if network == "allowlist" and not allow_net:
            # Fail closed: an operator who asked to restrict egress must never
            # boot with full egress because the allowlist came back empty.
            raise ValueError(
                "BoxliteWorkspace network='allowlist' requires a non-empty "
                "allow_net"
            )
        self._image = image
        self._drive_root = os.path.abspath(drive_root)
        self._mount_path = mount_path
        self._name = name or f"{NAME_PREFIX}{uuid.uuid4().hex[:12]}"
        self._cpus = cpus
        self._memory = memory  # MiB
        self._network = network
        self._allow_net = tuple(allow_net)
        # Set together in up(), cleared together in down().
        self._box: Any | None = None
        self._bridge: _LoopThread | None = None

    def session_id(self) -> str:
        """The box name — recorded by ``.workspace-session.json`` for the reaper."""
        return self._name

    # --- Workspace protocol ---------------------------------------------
    def up(self) -> None:
        # Idempotent (Workspace contract): a second up() on a live box returns
        # immediately — it must not create a second box and orphan the first box
        # and its loop thread. _box/_bridge are set together in up() and cleared
        # together in down(), so a down()ed (or never-booted) workspace still
        # boots here, like the docker backend's _cid guard.
        if self._box is not None and self._bridge is not None:
            return
        # Lazy import: keeps the default/registration path free of the pip dep.
        try:
            import boxlite
        except ImportError as exc:
            raise RuntimeError(
                "boxlite workspace needs the boxlite SDK: "
                "`pip install 'mini-ork[boxlite]'`, or set "
                "MO_SANDBOX_BACKEND=docker / leave it unset for the host"
            ) from exc

        os.makedirs(self._drive_root, exist_ok=True)

        bridge = _LoopThread()
        box = None
        try:
            # Options are built INSIDE the boot try so an SDK signature mismatch
            # (BoxOptions/NetworkSpec) surfaces as the loud RuntimeError below,
            # naming the box, image and host requirement — not a raw TypeError.
            opts_kwargs: dict[str, Any] = {
                "image": self._image,
                "volumes": [(self._drive_root, self._mount_path, False)],
                "auto_remove": True,
            }
            if self._cpus is not None:
                opts_kwargs["cpus"] = self._cpus
            if self._memory is not None:
                opts_kwargs["memory_mib"] = self._memory
            if self._network != "full":
                # Egress control is only emitted when the operator asked for it;
                # the default ``full`` passes no ``network`` at all.
                if self._network == "allowlist":
                    opts_kwargs["network"] = boxlite.NetworkSpec(
                        mode="enabled", allow_net=list(self._allow_net)
                    )
                else:  # "none"
                    opts_kwargs["network"] = boxlite.NetworkSpec(mode="disabled")
            opts = boxlite.BoxOptions(**opts_kwargs)

            box = bridge.run(
                lambda: boxlite.Boxlite.default().create(opts, name=self._name),
                timeout=300,
            )
            self._bridge = bridge
            self._box = box
            # create() returns a box in state `configured`; the first exec boots
            # it to `running`. Run one warm-up here so a box that cannot boot
            # fails up() (and is reaped), not the first user command.
            bridge.run(lambda: self._warmup(), timeout=120.0 + _BRIDGE_GRACE_S)
        except Exception as exc:  # boot failure → loud, never a silent fallback
            if box is not None:
                # Best-effort remove the box by name ON the bridge before the
                # loop is torn down, so a half-booted box does not leak.
                try:
                    bridge.run(
                        lambda: boxlite.Boxlite.default().remove(
                            self._name, force=True
                        ),
                        timeout=60,
                    )
                except Exception:  # fallback-guard: allow: a failed remove must not mask the boot error
                    pass
            self._box = None
            self._bridge = None
            bridge.close()
            raise RuntimeError(
                f"boxlite boot failed for {self._name!r} (image {self._image!r}): "
                f"{exc}. Requires macOS Apple Silicon Hypervisor.framework or "
                "Linux /dev/kvm."
            ) from exc

    async def _warmup(self) -> None:
        """Boot-probe: ``exec("true")`` so a box that cannot boot fails ``up()``.

        ``create()`` returns a box in state ``configured``; the first ``exec``
        boots it to ``running``. Running that boot here moves the failure from
        the first user command into ``up()``. Streams are drained and ``wait()``
        is awaited exactly as :meth:`_exec_coro` does; a non-zero exit raises so
        ``up()`` reaps the box and raises the boot error.
        """
        result, _stdout, _stderr = await self._exec_coro(
            ["true"], None, None, self._mount_path, 120.0
        )
        if result.exit_code != 0:
            raise RuntimeError(
                f"boxlite warm-up exec('true') exited {result.exit_code}"
            )

    async def _exec_coro(
        self,
        argv: Sequence[str],
        stdin: bytes | None,
        env: Sequence[tuple[str, str]] | None,
        cwd: str,
        timeout: float,
    ) -> tuple[Any, str, str]:
        box = self._box
        try:
            execution = await box.exec(
                argv[0],
                list(argv[1:]) or None,
                env or None,
                tty=False,  # A.1: no pseudo-TTY → nothing can open /dev/tty to block
                timeout_secs=float(timeout),
                cwd=cwd,
            )
        except Exception as exc:
            # Only an error HERE means the process never started (the spawn
            # fault, mapped to 127 by the caller). Errors from send_input/drain
            # below mean the process DID start and must stay loud.
            raise _ExecSpawnError(exc) from exc
        writer = execution.stdin()

        async def _feed() -> None:
            # Feed the prompt bytes (or just close for EOF) CONCURRENTLY with the
            # drains: a large prompt to a process that writes before it finishes
            # reading stdin can otherwise deadlock the pipe pair until the bridge
            # timeout.
            if stdin is not None:
                await writer.send_input(stdin)
            await writer.close()

        # Drain both streams AND feed stdin CONCURRENTLY: the two output
        # iterators share one pipe pair and feeding stdin shares the third, so
        # draining any one to completion first can full-pipe (or starve) another.
        drain_out = asyncio.create_task(_drain(execution.stdout()))
        drain_err = asyncio.create_task(_drain(execution.stderr()))
        feed = asyncio.create_task(_feed())
        try:
            results = await asyncio.gather(drain_out, drain_err, feed)
        except asyncio.CancelledError:
            raise
        except BaseException:
            # If one member raises (e.g. feeding stdin to a process that already
            # exited), gather() propagates the error but leaves the sibling drain
            # tasks running unawaited on the private loop. Cancel and await them
            # so no stranded task outlives the command.
            for task in (drain_out, drain_err, feed):
                if not task.done():
                    task.cancel()
            await asyncio.gather(drain_out, drain_err, feed, return_exceptions=True)
            raise
        stdout, stderr, _ = results
        try:
            result = await execution.wait()
        except Exception as exc:
            raise _ExecWaitError(exc) from exc
        return result, stdout, stderr

    def _run_exec(
        self,
        argv: Sequence[str],
        *,
        stdin: bytes | None,
        env: Sequence[tuple[str, str]] | None,
        cwd: str,
        timeout: float,
    ) -> tuple[int, str, str, bool]:
        """Run one exec; return ``(rc, stdout, stderr, timeout_enforced)``.

        The 4th element is True only when THIS backend enforced the timeout
        (bridge timeout, or a near-deadline signal kill), never when the command
        itself exited 124 — so ``exec`` only prefixes the "killed" note on a real
        timeout, not on e.g. ``timeout 5 make test`` returning 124 on its own.
        """
        if self._box is None or self._bridge is None:
            raise RuntimeError("BoxliteWorkspace used before up()")
        start = time.monotonic()
        try:
            result, stdout, stderr = self._bridge.run(
                lambda: self._exec_coro(argv, stdin, env, cwd, timeout),
                timeout=timeout + _BRIDGE_GRACE_S,
            )
        except TimeoutError:
            # The bridge exceeded timeout + grace: the SDK never returned, so
            # nothing of the command's output is reliably recoverable.
            return _TIMEOUT_RC, "", f"timeout after {timeout}s", True
        except _ExecWaitError as exc:
            # ``wait()`` raising is an SDK/VM fault, loud — never a normal exit.
            raise RuntimeError(
                f"boxlite exec failed in {self._name}: {exc.exc}"
            ) from exc
        except _ExecSpawnError as exc:
            # ``box.exec()`` raised — the process never STARTED (missing binary),
            # the analogue of the host's execve 127.
            return _SPAWN_FAIL_RC, "", f"spawn failed: {exc.exc}", False

        rc = result.exit_code
        if rc == -1:
            # The SDK's own "wait() failed" sentinel (an SDK/VM fault), loud.
            raise RuntimeError(
                f"boxlite exec failed in {self._name}: "
                f"{result.error_message or 'exit_code -1'}"
            )
        if rc < 0:  # killed by a signal
            elapsed = time.monotonic() - start
            if elapsed >= timeout - 0.5:
                # The SDK's own timeout kill (its `timeout_secs` fires ~on time).
                return _TIMEOUT_RC, stdout, stderr, True
            return 128 + abs(rc), stdout, stderr, False  # shell convention (128+signal)
        return rc, stdout, stderr, False

    def exec(self, cmd: str, *, cwd: str, timeout: int) -> tuple[int, str]:
        """Run ``cmd`` via ``sh -lc``; return ``(rc, stdout + stderr)``."""
        rc, out, err, timed_out = self._run_exec(
            ["sh", "-lc", cmd], stdin=None, env=None, cwd=cwd, timeout=timeout
        )
        merged = out + err
        if timed_out:
            return rc, f"timeout: exec exceeded {timeout}s and was killed\n" + merged
        return rc, merged

    def spawn(
        self,
        argv: Sequence[str],
        *,
        stdin: str,
        timeout: float,
        env: Mapping[str, str],
        cwd: str | None,
    ) -> tuple[int, str, str]:
        """Spawn the harness CLI *inside* the box (scope=agent) — the hybrid's
        box TRANSPORT for the dispatch spawn contract.

        Runs ``argv`` DIRECTLY (no shell) via ``box.exec``, mirroring the host
        ``spawn_local`` / docker ``spawn`` shape: the prompt rides on **stdin**
        as BYTES, stdout and stderr are kept **separate** (unlike :meth:`exec`,
        which merges), and the return code is faithful (127 stays 127). ``env``
        is filtered through :func:`_container_env` (allowlist) and passed as
        ``(key, value)`` tuples — in-process, never argv — so only the harness +
        provider keys cross, never the host's shell identity or unrelated
        secrets."""
        if not argv:
            raise ValueError("BoxliteWorkspace.spawn requires a non-empty argv")
        env_list = list(_container_env(env).items())
        rc, out, err, _timed_out = self._run_exec(
            argv,
            stdin=stdin.encode("utf-8"),
            env=env_list,
            cwd=cwd or self._mount_path,
            timeout=timeout,
        )
        return rc, out, err

    def put(self, content: str) -> str:
        """Write ``content`` to a fresh host file under the bind-mounted drive.

        No VM round-trip: the drive is bind-mounted, so a host write is already
        visible inside the box. Returns the in-VM path.
        """
        os.makedirs(self._drive_root, exist_ok=True)
        dest = f"put-{uuid.uuid4().hex[:8]}.txt"
        host_path = os.path.join(self._drive_root, dest)
        with open(host_path, "w", encoding="utf-8") as fh:
            fh.write(content)
        return f"{self._mount_path}/{dest}"

    def get(self, path: str) -> str:
        """Read ``path``: under ``mount_path`` → the host file (no VM round-trip,
        ``..``/absolute/symlink escapes rejected); anywhere else → ``cat`` inside
        the box."""
        mount = self._mount_path
        if path == mount or path.startswith(mount + "/"):
            rel = path[len(mount) + 1:] if path.startswith(mount + "/") else ""
            host_path = os.path.join(self._drive_root, rel) if rel else self._drive_root
            # Realpath BOTH sides and require the resolved host path to stay
            # under the resolved drive root. A ``..`` segment, an absolute rel
            # (``/workspace//etc/passwd`` resets os.path.join and drops the drive
            # root), and a symlink the VM wrote into the drive must all be
            # rejected, not silently read from the host.
            drive_real = os.path.realpath(self._drive_root)
            host_real = os.path.realpath(host_path)
            if os.path.commonpath([drive_real, host_real]) != drive_real:
                raise ValueError(f"get() path {path!r} escapes the workspace")
            # Open the checked, fully resolved path WITHOUT following a symlink
            # swapped in after the check: the VM can replace the resolved leaf
            # (or a parent directory) with a symlink between the realpath check
            # and the open, and a plain ``open(host_real)`` would follow it off
            # the drive. Walking the resolved components from a drive-root
            # directory fd with O_NOFOLLOW makes such a swap fail the open
            # instead of being followed.
            fd = _open_no_follow(
                drive_real, os.path.relpath(host_real, drive_real), path
            )
            try:
                fh = os.fdopen(fd, "r", encoding="utf-8")
            except BaseException:
                os.close(fd)
                raise
            with fh:
                return fh.read()
        rc, out = self.exec(f"cat -- {shlex.quote(path)}", cwd=mount, timeout=60)
        if rc != 0:
            raise RuntimeError(f"boxlite get failed for {path!r} (rc {rc}): {out}")
        return out

    def down(self) -> None:
        """Cattle: stop + remove the box. Idempotent and best-effort — a failed
        stop must not mask the caller's real result. The bind-mount source (the
        shared drive) is the pet and is deliberately untouched."""
        box = self._box
        bridge = self._bridge
        self._box = None
        self._bridge = None
        if box is not None and bridge is not None:
            try:
                bridge.run(lambda: box.stop(), timeout=60)
            except Exception:
                # Fall back to a hard remove by name; never raise from teardown.
                try:
                    import boxlite

                    bridge.run(
                        lambda: boxlite.Boxlite.default().remove(
                            self._name, force=True
                        ),
                        timeout=60,
                    )
                except Exception:  # fallback-guard: allow: a failed hard remove must not mask the caller's real result
                    pass
        if bridge is not None:
            bridge.close()
        return None


def sweep_boxes(*, max_age_s: int, dry_run: bool, now: float | None = None) -> list[str]:
    """Reap leaked ``mo-bl-`` boxes older than ``max_age_s``; fail-open.

    Uses a temporary loop thread to list ``list_info()``, keeps only boxes whose
    name starts with :data:`NAME_PREFIX`, and force-removes those whose
    ``created_at`` predates ``now - max_age_s``. An unparseable ``created_at`` is
    SKIPPED (never reap on a guess). Any missing SDK or SDK error yields ``[]``
    and raises nothing.
    """
    try:
        import boxlite
    except Exception:
        return []
    bridge = _LoopThread()
    try:
        infos = bridge.run(lambda: boxlite.Boxlite.default().list_info(), timeout=60)
        clock = time.time() if now is None else now
        reaped: list[str] = []
        for info in infos:
            name = getattr(info, "name", None)
            if not isinstance(name, str) or not name.startswith(NAME_PREFIX):
                continue
            created_raw = getattr(info, "created_at", None)
            if not created_raw:
                continue
            try:
                created = datetime.fromisoformat(str(created_raw))
                if created.tzinfo is None:
                    # A naive stamp carries no offset: BoxLite timestamps are
                    # UTC, so read it as UTC rather than host-local time (a host
                    # east of Greenwich would otherwise age a fresh box by its
                    # whole offset and reap it too early).
                    created = created.replace(tzinfo=timezone.utc)
                created = created.timestamp()
            except (ValueError, TypeError):
                continue  # unparseable age → skip, never reap on a guess
            if clock - created <= max_age_s:
                continue  # too young — this may be a live run's warm box
            if not dry_run:
                try:
                    bridge.run(
                        lambda: boxlite.Boxlite.default().remove(name, force=True),
                        timeout=60,
                    )
                except Exception:
                    continue  # one box's failure never fails the sweep
            reaped.append(name)
    except Exception:
        # Fail-open: any SDK/list/loop surprise yields [] and raises nothing.
        return []
    finally:
        bridge.close()
    return reaped


def reap_box(name: str, *, dry_run: bool = False) -> list[str]:
    """Fail-open immediate reap of one named box.

    Only a name starting with :data:`NAME_PREFIX` is ever touched. Returns
    ``[name]`` when it was removed (or would be, under ``dry_run``), else ``[]``.
    """
    if not name or not name.startswith(NAME_PREFIX):
        return []
    if dry_run:
        return [name]
    try:
        import boxlite
    except Exception:
        return []
    bridge = _LoopThread()
    try:
        bridge.run(
            lambda: boxlite.Boxlite.default().remove(name, force=True), timeout=60
        )
    except Exception:
        bridge.close()
        return []
    bridge.close()
    return [name]


def _num_env(name: str, src: Mapping[str, str], cast: Any) -> Any | None:
    """Parse a numeric env var, or ``None`` when unset/blank.

    A malformed value raises ``RuntimeError`` NAMING the variable (never echoing
    its value) — fail closed, unlike microvm's silent-``None`` ``_int_env``.
    """
    raw = (src.get(name) or "").strip()
    if not raw:
        return None
    try:
        return cast(raw)
    except (ValueError, TypeError):
        raise RuntimeError(f"{name} is set to a non-numeric value; expected a number") from None


def _split_allow_net(raw: str) -> list[str]:
    """Comma-separated ``MO_SANDBOX_ALLOW_NET`` → list of hosts (blanks dropped)."""
    return [part.strip() for part in raw.split(",") if part.strip()]


def _factory(**kwargs: Any) -> BoxliteWorkspace:
    """Build a :class:`BoxliteWorkspace`, filling image/drive/limits from env.

    ``env`` is an optional scoped mapping (default ``os.environ``); every config
    read — image, drive root, CPU/memory limits, network and allowlist — comes
    from that ONE source, the same contract the ``microvm`` factory honors.
    """
    scoped_env = kwargs.pop("env", None)
    src = scoped_env if scoped_env is not None else os.environ
    image = kwargs.pop("image", None) or src.get("MO_SANDBOX_IMAGE")
    if not image:
        raise RuntimeError(
            "boxlite workspace requires an image: pass image= or set "
            "MO_SANDBOX_IMAGE"
        )
    drive_root = kwargs.pop("drive_root", None) or src.get("MO_SHARED_DRIVE_ROOT")
    if not drive_root:
        raise RuntimeError(
            "boxlite workspace requires a drive_root: pass drive_root= or set "
            "MO_SHARED_DRIVE_ROOT"
        )
    kwargs.setdefault("cpus", _num_env("MO_SANDBOX_CPU", src, float))
    kwargs.setdefault("memory", _num_env("MO_SANDBOX_MEMORY", src, int))
    kwargs.setdefault("network", src.get("MO_SANDBOX_NETWORK") or "full")
    kwargs.setdefault(
        "allow_net", _split_allow_net(src.get("MO_SANDBOX_ALLOW_NET") or "")
    )
    return BoxliteWorkspace(image=image, drive_root=drive_root, **kwargs)


def register() -> None:
    """Register the ``boxlite`` backend (idempotent, last-write-wins)."""
    register_workspace_backend("boxlite", _factory)


# Import-time effect: register the factory. This is the ONLY thing importing
# this module does — no SDK import, no I/O — matching the ``microvm`` backend.
register()
