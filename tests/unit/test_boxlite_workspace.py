"""Unit tests for the BoxLite ``Workspace`` backend (Done When 1-8, 10).

Everything here is hermetic: the ``boxlite`` SDK is faked in-process with a
``types.ModuleType`` installed into ``sys.modules``, so no VM is booted, no
image is pulled and no network is touched. The fake's coroutines are ordinary
``async def`` functions, so they run on the backend's real ``_LoopThread`` —
exercising the async→sync bridge for real, without the greenlet ``Sync*`` API.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest

from mini_ork.runtime import sandbox_reaper
from mini_ork.runtime.backends import boxlite as boxlite_backend
from mini_ork.runtime.sandbox import Workspace, get_workspace


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _aiter(chunks):
    async def gen():
        for chunk in chunks:
            await asyncio.sleep(0)
            yield chunk
    return gen()


class _FakeWriter:
    def __init__(self, rt):
        self._rt = rt

    async def send_input(self, data):
        self._rt.stdin_log.append(("send", data))

    async def close(self):
        self._rt.stdin_log.append(("close", None))


class _FakeExecution:
    def __init__(self, rt):
        self._rt = rt
        self._cfg = dict(rt.exec_config)

    def stdin(self):
        return _FakeWriter(self._rt)

    def stdout(self):
        return _aiter(self._cfg["stdout_chunks"])

    def stderr(self):
        return _aiter(self._cfg["stderr_chunks"])

    async def wait(self):
        if self._cfg["wait_raises"] is not None:
            raise self._cfg["wait_raises"]
        return types.SimpleNamespace(
            exit_code=self._cfg["exit_code"],
            error_message=self._cfg["error_message"],
        )


class _FakeBox:
    def __init__(self, rt, name):
        self._rt = rt
        self.name = name

    async def exec(self, command, args=None, env=None, tty=None,
                   user=None, timeout_secs=None, cwd=None):
        self._rt.exec_calls.append({
            "command": command,
            "args": args,
            "env": env,
            "tty": tty,
            "timeout_secs": timeout_secs,
            "cwd": cwd,
        })
        delay = self._rt.exec_config.get("delay") or 0.0
        if delay:
            await asyncio.sleep(delay)
        if self._rt.exec_raises is not None:
            raise self._rt.exec_raises
        return _FakeExecution(self._rt)

    async def stop(self):
        self._rt.stops.append(self.name)
        if self._rt.stop_raises is not None:
            raise self._rt.stop_raises
        return None


class _FakeRuntime:
    def __init__(self):
        self.exec_config = {
            "exit_code": 0,
            "error_message": None,
            "stdout_chunks": [b"fake-stdout\n"],
            "stderr_chunks": [b"fake-stderr\n"],
            "delay": 0.0,
            "wait_raises": None,
        }
        self.exec_raises = None
        self.stop_raises = None
        self.remove_raises = None
        self.create_raises = None
        self.list_info_result = []
        self.list_info_raises = None
        self.created = []
        self.removed = []
        self.exec_calls = []
        self.stdin_log = []
        self.stops = []

    async def create(self, opts=None, name=None):
        if self.create_raises is not None:
            raise self.create_raises
        self.created.append((opts, name))
        return _FakeBox(self, name)

    async def list_info(self):
        if self.list_info_raises is not None:
            raise self.list_info_raises
        return list(self.list_info_result)

    async def remove(self, id_or_name=None, force=False):
        self.removed.append((id_or_name, force))
        if self.remove_raises is not None:
            raise self.remove_raises
        return None


def _build_fake_sdk():
    runtime = _FakeRuntime()
    module = types.ModuleType("boxlite")
    module.__doc__ = "fake boxlite SDK for unit tests"

    class BoxOptions:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class NetworkSpec:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class ExecutionError(Exception):
        pass

    class Boxlite:
        @staticmethod
        def default():
            return runtime

    module.BoxOptions = BoxOptions
    module.NetworkSpec = NetworkSpec
    module.ExecutionError = ExecutionError
    module.Boxlite = Boxlite
    return module, runtime


def _box_info(name, created_at):
    return types.SimpleNamespace(
        id=f"id-{name}",
        name=name,
        created_at=created_at,
        state=types.SimpleNamespace(status="running"),
    )


@pytest.fixture
def fake_sdk(monkeypatch):
    module, runtime = _build_fake_sdk()
    monkeypatch.setitem(sys.modules, "boxlite", module)
    return types.SimpleNamespace(mod=module, rt=runtime)


@pytest.fixture
def no_sdk(monkeypatch):
    # Block ``import boxlite`` entirely: on a host with the real SDK installed,
    # delitem would let the next import load it (and let a "SDK absent" test
    # touch real boxes). ``None`` in sys.modules makes ``import boxlite`` raise
    # ImportError.
    monkeypatch.setitem(sys.modules, "boxlite", None)


@pytest.fixture
def make_ws(tmp_path):
    def _make(**kwargs):
        kwargs.setdefault("image", "alpine:latest")
        kwargs.setdefault("drive_root", str(tmp_path / "drive"))
        return boxlite_backend.BoxliteWorkspace(**kwargs)
    return _make


# --- registration + error paths (Done When 1-3) ----------------------------


def test_get_workspace_resolves_boxlite_without_sdk(no_sdk, tmp_path):
    ws = get_workspace("boxlite", image="alpine:latest",
                       drive_root=str(tmp_path / "drive"))
    assert isinstance(ws, boxlite_backend.BoxliteWorkspace)
    assert isinstance(ws, Workspace)  # satisfies the runtime_checkable protocol
    assert sys.modules.get("boxlite") is None  # resolving must not import the SDK


def test_up_without_sdk_names_remedy(no_sdk, tmp_path):
    ws = boxlite_backend.BoxliteWorkspace(
        image="alpine:latest", drive_root=str(tmp_path / "drive")
    )
    with pytest.raises(RuntimeError) as excinfo:
        ws.up()
    msg = str(excinfo.value)
    assert "mini-ork[boxlite]" in msg
    assert "MO_SANDBOX_BACKEND=docker" in msg or "docker" in msg


def test_exec_spawn_before_up_raise(no_sdk, tmp_path):
    ws = boxlite_backend.BoxliteWorkspace(
        image="alpine:latest", drive_root=str(tmp_path / "drive")
    )
    with pytest.raises(RuntimeError):
        ws.exec("true", cwd="/workspace", timeout=5)
    with pytest.raises(RuntimeError):
        ws.spawn(["sh", "-c", "true"], stdin="", timeout=5.0, env={}, cwd=None)


# --- up() → BoxOptions / NetworkSpec (Done When 4) --------------------------


def test_up_passes_boxoptions_volumes_and_name(fake_sdk, make_ws, tmp_path):
    ws = make_ws()
    ws.up()
    assert len(fake_sdk.rt.created) == 1
    opts, name = fake_sdk.rt.created[0]

    assert name == ws.session_id()
    assert name.startswith("mo-bl-")

    kw = opts.kwargs
    assert kw["image"] == "alpine:latest"
    assert kw["auto_remove"] is True
    volumes = kw["volumes"]
    assert isinstance(volumes, list) and len(volumes) == 1
    host, guest, ro = volumes[0]
    assert (guest, ro) == ("/workspace", False)
    assert host == os.path.abspath(str(tmp_path / "drive"))
    assert (tmp_path / "drive").is_dir()  # up() creates the drive dir
    assert kw.get("cpus") is None and kw.get("memory_mib") is None

    ws2 = make_ws(cpus=2.0, memory=512)
    ws2.up()
    kw2 = fake_sdk.rt.created[-1][0].kwargs
    assert kw2["cpus"] == 2.0
    assert kw2["memory_mib"] == 512


def test_network_modes_map_to_networkspec(fake_sdk, make_ws):
    ws = make_ws(network="allowlist", allow_net=["a.example", "b.example"])
    ws.up()
    spec = fake_sdk.rt.created[-1][0].kwargs.get("network")
    assert spec is not None
    assert spec.kwargs.get("mode") == "enabled"
    assert list(spec.kwargs.get("allow_net") or []) == ["a.example", "b.example"]

    ws2 = make_ws(network="none")
    ws2.up()
    spec2 = fake_sdk.rt.created[-1][0].kwargs.get("network")
    assert spec2 is not None
    assert spec2.kwargs.get("mode") == "disabled"

    ws3 = make_ws(network="full")
    ws3.up()
    assert not fake_sdk.rt.created[-1][0].kwargs.get("network")


# --- return-code normalisation + streams (Done When 5) ----------------------


def test_signal_kill_after_timeout_is_124(fake_sdk, make_ws):
    fake_sdk.rt.exec_config.update(
        exit_code=-15, delay=0.8,
        stdout_chunks=[b"partial-out\n"], stderr_chunks=[b"partial-err\n"],
    )
    ws = make_ws()
    ws.up()
    rc, out, err = ws.spawn(["sleep", "30"], stdin="", timeout=1.0,
                            env={}, cwd=None)
    assert rc == 124
    assert out == "partial-out\n"
    assert err == "partial-err\n"


def test_signal_kill_before_timeout_is_137(fake_sdk, make_ws):
    fake_sdk.rt.exec_config.update(exit_code=-9, delay=0.05)
    ws = make_ws()
    ws.up()
    rc, _out, _err = ws.spawn(["busybox"], stdin="", timeout=30.0,
                              env={}, cwd=None)
    assert rc == 137  # 128 + 9


def test_vm_fault_is_loud(fake_sdk, make_ws):
    ws = make_ws()
    ws.up()

    fake_sdk.rt.exec_config.update(exit_code=-1, error_message="vm died")
    with pytest.raises(RuntimeError) as excinfo:
        ws.spawn(["true"], stdin="", timeout=5.0, env={}, cwd=None)
    assert "boxlite exec failed" in str(excinfo.value)
    assert ws.session_id() in str(excinfo.value)

    fake_sdk.rt.exec_config.update(exit_code=0, wait_raises=OSError("bridge collapsed"))
    with pytest.raises(RuntimeError, match="boxlite exec failed"):
        ws.spawn(["true"], stdin="", timeout=5.0, env={}, cwd=None)


def test_exec_merges_streams_and_keeps_127(fake_sdk, make_ws):
    fake_sdk.rt.exec_config.update(
        exit_code=127, stdout_chunks=[b"OUT1\n"], stderr_chunks=[b"ERR1\n"],
    )
    ws = make_ws()
    ws.up()
    rc, out = ws.exec("nosuchbinary --version", cwd="/workspace", timeout=5)
    assert rc == 127
    assert out == "OUT1\nERR1\n"

    call = fake_sdk.rt.exec_calls[-1]
    assert call["command"] == "sh"
    assert call["args"] == ["-lc", "nosuchbinary --version"]
    assert call["env"] is None
    assert call["tty"] is False
    assert call["cwd"] == "/workspace"
    assert call["timeout_secs"] == 5.0
    assert fake_sdk.rt.stdin_log == [("close", None)]  # stdin closed → EOF


def test_spawn_separate_streams_stdin_and_tty(fake_sdk, make_ws):
    fake_sdk.rt.exec_config.update(
        exit_code=0,
        stdout_chunks=[b"byte-", "str\n"],
        stderr_chunks=[b"E\xff"],
    )
    ws = make_ws()
    ws.up()
    rc, out, err = ws.spawn(["claude", "--print"], stdin="hello prompt\n",
                            timeout=5.0, env={}, cwd=None)
    assert rc == 0
    assert out == "byte-str\n"
    assert err == "E�"  # invalid UTF-8 replaced

    call = fake_sdk.rt.exec_calls[-1]
    assert call["command"] == "claude"
    assert call["args"] == ["--print"]
    assert call["tty"] is False
    assert call["cwd"] == "/workspace"
    assert call["timeout_secs"] == 5.0
    assert not call["env"]
    assert fake_sdk.rt.stdin_log == [("send", b"hello prompt\n"), ("close", None)]


def test_executionerror_maps_to_127(fake_sdk, make_ws):
    fake_sdk.rt.exec_raises = fake_sdk.mod.ExecutionError(
        "exec failed: spawn nosuch: no such file or directory"
    )
    ws = make_ws()
    ws.up()
    rc, out, err = ws.spawn(["nosuch"], stdin="", timeout=5.0, env={}, cwd=None)
    assert rc == 127
    assert out == ""
    assert "spawn failed" in err


def test_bridge_timeout_returns_124(fake_sdk, make_ws, monkeypatch):
    monkeypatch.setattr(boxlite_backend, "_BRIDGE_GRACE_S", 0.05)
    fake_sdk.rt.exec_config.update(delay=3.0, exit_code=0)
    ws = make_ws()
    ws.up()
    rc, out, err = ws.spawn(["sleep", "30"], stdin="", timeout=0.2,
                            env={}, cwd=None)
    assert rc == 124
    assert out == ""
    assert "timeout after 0.2s" in err


def test_exec_timeout_message(fake_sdk, make_ws):
    fake_sdk.rt.exec_config.update(
        exit_code=-15, delay=0.8,
        stdout_chunks=[b"part-out\n"], stderr_chunks=[b"part-err\n"],
    )
    ws = make_ws()
    ws.up()
    rc, out = ws.exec("sleep 30", cwd="/workspace", timeout=1)
    assert rc == 124
    assert out.startswith("timeout: exec exceeded 1s and was killed\n")
    assert "part-out" in out and "part-err" in out


def test_exec_natural_124_not_prefixed_as_timeout(fake_sdk, make_ws):
    # A command that exits 124 ON ITS OWN (e.g. `timeout 5 make test` inside the
    # box) must not get the "exec exceeded ... was killed" prefix — that note is
    # only for timeouts THIS backend enforced.
    fake_sdk.rt.exec_config.update(
        exit_code=124, stdout_chunks=[b"timed out inside\n"], stderr_chunks=[],
    )
    ws = make_ws()
    ws.up()
    rc, out = ws.exec("timeout 5 make test", cwd="/workspace", timeout=60)
    assert rc == 124
    assert out == "timed out inside\n"
    assert not out.startswith("timeout: exec exceeded")


# --- env allowlist (Done When 6) -------------------------------------------


def test_spawn_env_allowlist(fake_sdk, make_ws):
    ws = make_ws()
    ws.up()
    env = {
        "ANTHROPIC_API_KEY": "sk-spec",
        "AWS_SECRET_ACCESS_KEY": "shh",
        "ZZ_AMBIENT_SENTINEL": "zz",
        "PATH": "/usr/bin:/bin",
    }
    ws.spawn(["claude"], stdin="", timeout=5.0, env=env, cwd=None)

    passed = fake_sdk.rt.exec_calls[-1]["env"]
    assert isinstance(passed, list) and all(len(tuple(p)) == 2 for p in passed)
    pairs = [tuple(p) for p in passed]
    keys = [k for k, _v in pairs]
    assert ("ANTHROPIC_API_KEY", "sk-spec") in pairs
    assert "AWS_SECRET_ACCESS_KEY" not in keys
    assert "ZZ_AMBIENT_SENTINEL" not in keys
    assert "PATH" not in keys


# --- constructor + factory validation (Done When 7) -------------------------


def test_constructor_validation(make_ws):
    with pytest.raises(ValueError):
        make_ws(image="")
    with pytest.raises(ValueError):
        make_ws(drive_root="")
    with pytest.raises(ValueError):
        make_ws(network="sometimes")
    with pytest.raises(ValueError):
        make_ws(network="allowlist", allow_net=[])


def test_factory_errors_name_the_variable(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match="MO_SANDBOX_IMAGE"):
        boxlite_backend._factory(env={})
    with pytest.raises(RuntimeError, match="MO_SANDBOX_MEMORY"):
        boxlite_backend._factory(env={
            "MO_SANDBOX_IMAGE": "alpine:latest",
            "MO_SHARED_DRIVE_ROOT": str(tmp_path),
            "MO_SANDBOX_MEMORY": "not-a-number",
        })
    monkeypatch.delenv("MO_SANDBOX_IMAGE", raising=False)
    monkeypatch.delenv("MO_SHARED_DRIVE_ROOT", raising=False)
    with pytest.raises(RuntimeError, match="MO_SANDBOX_IMAGE"):
        boxlite_backend._factory()


def test_factory_env_parsing_fail_closed(tmp_path):
    ws = boxlite_backend._factory(
        image="alpine:latest",
        drive_root=str(tmp_path / "d1"),
        env={
            "MO_SANDBOX_CPU": "1.5",
            "MO_SANDBOX_MEMORY": "256",
            "MO_SANDBOX_NETWORK": "allowlist",
            "MO_SANDBOX_ALLOW_NET": "a.example,, ,b.example",
        },
    )
    assert isinstance(ws, boxlite_backend.BoxliteWorkspace)

    with pytest.raises(ValueError):
        boxlite_backend._factory(
            image="alpine:latest",
            drive_root=str(tmp_path / "d2"),
            env={
                "MO_SANDBOX_NETWORK": "allowlist",
                "MO_SANDBOX_ALLOW_NET": " , ,",
            },
        )


def test_put_get_roundtrip_and_escape(make_ws, tmp_path):
    (tmp_path / "drive").mkdir(parents=True, exist_ok=True)
    ws = make_ws()
    vm_path = ws.put("héllo spec\n")
    assert vm_path.startswith("/workspace/put-")
    assert vm_path.endswith(".txt")
    stem = vm_path.rsplit("/", 1)[-1][len("put-"):-len(".txt")]
    assert len(stem) == 8
    assert all(c in "0123456789abcdef" for c in stem)

    host_files = list((tmp_path / "drive").glob("put-*.txt"))
    assert len(host_files) == 1
    assert host_files[0].read_text(encoding="utf-8") == "héllo spec\n"
    assert ws.get(vm_path) == "héllo spec\n"

    with pytest.raises(ValueError):
        ws.get("/workspace/../escape.txt")


def test_get_absolute_rel_and_symlink_escapes_are_rejected(make_ws, tmp_path):
    (tmp_path / "drive").mkdir(parents=True, exist_ok=True)
    ws = make_ws()

    # An absolute rel resets os.path.join and drops the drive root, so the old
    # ".." segment check missed it. The realpath guard must reject it too.
    with pytest.raises(ValueError):
        ws.get("/workspace//etc/passwd")

    # A symlink the VM wrote into the drive must not read a host file outside it.
    outside = tmp_path / "outside.txt"
    outside.write_text("host secret", encoding="utf-8")
    (tmp_path / "drive" / "leak").symlink_to(outside)
    with pytest.raises(ValueError):
        ws.get("/workspace/leak")


def test_get_outside_mount_uses_exec(fake_sdk, make_ws):
    ws = make_ws()
    ws.up()
    fake_sdk.rt.exec_config.update(exit_code=1, stderr_chunks=[b"cat: nope\n"])
    with pytest.raises(RuntimeError):
        ws.get("/etc/hostname")
    call = fake_sdk.rt.exec_calls[-1]
    assert call["command"] == "sh"
    assert "cat -- /etc/hostname" in " ".join(call["args"])


def test_up_failure_names_requirements(fake_sdk, make_ws):
    fake_sdk.rt.create_raises = RuntimeError("hypervisor says no")
    ws = make_ws()
    with pytest.raises(RuntimeError) as excinfo:
        ws.up()
    msg = str(excinfo.value)
    assert "alpine:latest" in msg
    assert "hypervisor says no" in msg
    assert "Hypervisor.framework" in msg or "/dev/kvm" in msg
    assert ws.session_id() in msg


def test_down_swallow_and_never_touch_drive(fake_sdk, make_ws, tmp_path):
    ws = make_ws()
    ws.up()
    sentinel = tmp_path / "drive" / "sentinel.txt"
    sentinel.write_text("pet", encoding="utf-8")

    fake_sdk.rt.stop_raises = RuntimeError("stop failed")
    fake_sdk.rt.remove_raises = RuntimeError("remove failed")

    ws.down()
    ws.down()  # idempotent

    assert fake_sdk.rt.stops
    assert any(n == ws.session_id() and f is True
               for n, f in fake_sdk.rt.removed)
    assert sentinel.read_text(encoding="utf-8") == "pet"
    assert (tmp_path / "drive").is_dir()


# --- sweep + reap (Done When 8) --------------------------------------------


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def _sample_boxes(now: float):
    return [
        _box_info("mo-bl-old", _iso(now - 1000)),
        _box_info("mo-bl-new", _iso(now - 10)),
        _box_info("other-old", _iso(now - 1000)),
        _box_info("mo-bl-baddate", "not-a-timestamp"),
    ]


def test_sweep_filters_prefix_age_and_bad_dates(fake_sdk):
    now = time.time()
    fake_sdk.rt.list_info_result = _sample_boxes(now)
    reaped = boxlite_backend.sweep_boxes(max_age_s=100, dry_run=False, now=now)
    assert sorted(reaped) == ["mo-bl-old"]
    assert fake_sdk.rt.removed == [("mo-bl-old", True)]


def test_sweep_dry_run(fake_sdk):
    now = time.time()
    fake_sdk.rt.list_info_result = _sample_boxes(now)
    reaped = boxlite_backend.sweep_boxes(max_age_s=100, dry_run=True, now=now)
    assert sorted(reaped) == ["mo-bl-old"]
    assert fake_sdk.rt.removed == []


def test_sweep_fail_open(monkeypatch, fake_sdk):
    monkeypatch.setitem(sys.modules, "boxlite", None)
    assert boxlite_backend.sweep_boxes(max_age_s=0, dry_run=False) == []
    assert sandbox_reaper.reap_boxlite(max_age_s=60) == []

    monkeypatch.setitem(sys.modules, "boxlite", fake_sdk.mod)
    fake_sdk.rt.list_info_raises = RuntimeError("sdk exploded")
    assert boxlite_backend.sweep_boxes(max_age_s=0, dry_run=False) == []
    assert sandbox_reaper.reap_boxlite(max_age_s=60) == []


def test_reap_box_prefix_guard(fake_sdk):
    assert boxlite_backend.reap_box("mo-bl-target", dry_run=False) == ["mo-bl-target"]
    assert ("mo-bl-target", True) in fake_sdk.rt.removed
    assert boxlite_backend.reap_box("foreign-box", dry_run=False) == []
    assert all(name != "foreign-box" for name, _f in fake_sdk.rt.removed)
    assert boxlite_backend.reap_box("mo-bl-dry", dry_run=True) == ["mo-bl-dry"]
    assert ("mo-bl-dry", True) not in fake_sdk.rt.removed


def test_reap_by_marker_dispatches_boxlite(fake_sdk, tmp_path):
    def _marker_dir(name: str):
        d = tmp_path / name
        d.mkdir()
        (d / ".workspace-session.json").write_text(
            json.dumps({"backend": "boxlite", "session_id": "mo-bl-abc",
                        "run_id": "r", "created_at": _iso(time.time())}),
            encoding="utf-8",
        )
        return d

    dry_dir = _marker_dir("dry")
    assert sandbox_reaper.reap_by_marker(dry_dir, dry_run=True) == ["mo-bl-abc"]
    assert fake_sdk.rt.removed == []
    assert (dry_dir / ".workspace-session.json").is_file()

    live_dir = _marker_dir("live")
    assert sandbox_reaper.reap_by_marker(live_dir) == ["mo-bl-abc"]
    assert ("mo-bl-abc", True) in fake_sdk.rt.removed
    assert not (live_dir / ".workspace-session.json").exists()


# --- live smoke script (Done When 10) ---------------------------------------


def test_smoke_script_exits_2_without_sdk(tmp_path):
    script = _repo_root() / "scripts" / "smoke_boxlite_workspace.py"
    assert script.is_file()

    blocker = tmp_path / "blocker"
    blocker.mkdir()
    (blocker / "boxlite.py").write_text(
        'raise ImportError("unit-test blocker: boxlite SDK hidden")\n',
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(blocker), str(_repo_root())])
    proc = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True, text=True, cwd=str(_repo_root()), env=env, timeout=300,
    )
    assert proc.returncode == 2, (
        f"rc={proc.returncode} stdout={proc.stdout!r} stderr={proc.stderr!r}"
    )
    combined = proc.stdout + proc.stderr
    assert "boxlite" in combined.lower()
    assert "mini-ork[boxlite]" in combined
    assert "Traceback" not in combined
