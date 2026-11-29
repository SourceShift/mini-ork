"""Daemon-free tests for the ``aio`` workspace backend (Done When 1–7).

Every docker invocation is intercepted — ``AioWorkspace._docker``, the module-level
``_http_status`` readiness seam and ``sandbox_reaper._run`` are monkeypatched — so no
docker CLI, daemon, image pull or socket is ever touched. The ``docker.py`` refactor
(``_docker(env=)`` / ``_run_args`` / ``_run_env`` / ``_after_run``) is pinned here by
literal argv lists, since no pre-existing test pins the full ``up()`` argv.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import mini_ork.runtime.backends.docker as docker_mod
from mini_ork.runtime.sandbox import get_workspace, known_workspace_backends

_IMAGE = "ghcr.io/agent-infra/sandbox:1.11.0"
_CID = "aio-cid-123"


def _aio_mod():
    import mini_ork.runtime.backends.aio as aio_mod

    return aio_mod


def _has_pair(argv, *pair):
    pair = list(pair)
    n = len(pair)
    return any(list(argv[i : i + n]) == pair for i in range(len(argv) - n + 1))


class _FakeDocker:
    def __init__(self, *, cid=_CID, port_stdout="127.0.0.1:49153\n", logs_stdout="aio-log-tail\n"):
        self.calls = []
        self.cid = cid
        self._port_stdout = port_stdout
        self._logs_stdout = logs_stdout

    def __call__(self, *args, **kwargs):
        self.calls.append({"argv": list(args), "kwargs": kwargs})
        head = args[0] if args else ""
        if head == "info":
            out = "27.0.1\n"
        elif head == "run":
            out = f"{self.cid}\n"
        elif head == "port":
            out = self._port_stdout
        elif head == "logs":
            out = self._logs_stdout
        else:
            out = ""
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    def argvs(self, head):
        return [c["argv"] for c in self.calls if c["argv"][:1] == [head]]

    def all_elements(self):
        return [el for c in self.calls for el in c["argv"]]


class _FakeProbe:
    def __init__(self, status):
        self.status = status
        self.calls = []

    def __call__(self, url, headers, timeout):
        self.calls.append({"url": url, "headers": dict(headers or {}), "timeout": timeout})
        return self.status


@pytest.fixture(autouse=True)
def _clean_sandbox_env(monkeypatch):
    for var in (
        "MO_SANDBOX_IMAGE",
        "MO_SHARED_DRIVE_ROOT",
        "MO_SANDBOX_CPU",
        "MO_SANDBOX_MEMORY",
        "MO_SANDBOX_BACKEND",
        "MO_SANDBOX_SCOPE",
        "MO_AIO_BROWSER",
        "MO_AIO_READY_TIMEOUT",
    ):
        monkeypatch.delenv(var, raising=False)


def _fake_up(monkeypatch, ws, *, probe=None, fake=None):
    aio_mod = _aio_mod()
    fake = fake if fake is not None else _FakeDocker()
    probe = probe if probe is not None else _FakeProbe(200)
    monkeypatch.setattr(aio_mod.AioWorkspace, "_docker", fake)
    monkeypatch.setattr(aio_mod, "_http_status", probe)
    ws.up()
    return fake, probe


# --- Done When 1: the docker.py refactor is behaviour-preserving -------------


def test_docker_run_args_is_the_legacy_up_argv(tmp_path, monkeypatch):
    drive = os.path.abspath(str(tmp_path))
    monkeypatch.setenv("MO_SPEC_PRESENT_KEY", "secret-value-never-in-argv")
    monkeypatch.delenv("MO_SPEC_ABSENT_KEY", raising=False)
    ws = docker_mod.DockerWorkspace(
        image="img.spec/sandbox:1.2",
        drive_root=drive,
        name="mo-ws-spec",
        cpu="1.5",
        memory="512m",
        env_passthrough=("MO_SPEC_PRESENT_KEY", "MO_SPEC_ABSENT_KEY"),
    )
    assert ws._run_args() == [
        "run",
        "-d",
        "--name",
        "mo-ws-spec",
        "--label",
        "mo.sandbox=1",
        "-v",
        f"{drive}:/workspace",
        "-w",
        "/workspace",
        "--cpus",
        "1.5",
        "--memory",
        "512m",
        "-e",
        "MO_SPEC_PRESENT_KEY",
        "img.spec/sandbox:1.2",
        "sh",
        "-c",
        "sleep infinity",
    ]
    assert ws._run_env() is None


def test_docker_up_delegates_to_hooks(tmp_path, monkeypatch):
    calls = []
    after_run = []

    class _FakeDocker:
        def __call__(self, *args, timeout=None, input_text=None, env=None):
            calls.append({"argv": list(args), "timeout": timeout, "env": env})
            head = args[0] if args else ""
            out = "delegate-cid-42\n" if head == "run" else ("alive\n" if head == "info" else "")
            return SimpleNamespace(returncode=0, stdout=out, stderr="")

    monkeypatch.setattr(docker_mod.DockerWorkspace, "_docker", _FakeDocker())
    ws = docker_mod.DockerWorkspace(image="img.spec:1", drive_root=str(tmp_path), name="mo-ws-delegate")
    monkeypatch.setattr(ws, "_after_run", lambda: after_run.append(True))

    ws.up()

    run_calls = [c for c in calls if c["argv"][:1] == ["run"]]
    assert len(run_calls) == 1
    assert run_calls[0]["argv"] == ws._run_args()
    assert run_calls[0]["timeout"] == 180
    assert run_calls[0]["env"] is None
    assert ws._cid == "delegate-cid-42"
    assert after_run == [True]
    assert docker_mod.DockerWorkspace(image="img.spec:1", drive_root=str(tmp_path))._after_run() is None


# --- Done When 2: catalog resolution, no docker touched ---------------------


def test_aio_is_a_known_backend():
    assert "aio" in known_workspace_backends()


def test_fresh_interpreter_imports_no_backend():
    """Done When 2: a fresh interpreter importing ``mini_ork.runtime.sandbox``
    loads no backend module — the catalog holds module-path strings and is only
    imported inside ``get_workspace``'s registry-miss path."""
    import mini_ork

    root = str(Path(mini_ork.__file__).resolve().parents[1])
    code = "\n".join(
        [
            "import sys",
            "import mini_ork.runtime.sandbox as sb",
            "loaded = sorted(m for m in sys.modules if m.startswith('mini_ork.runtime.backends'))",
            "assert not loaded, 'sandbox import pulled in backend modules: %r' % (loaded,)",
            "assert 'aio' in sb.known_workspace_backends()",
            "print('SPEC-LAZY-OK')",
        ]
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = root + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        cwd=root,
        timeout=60,
    )
    assert result.returncode == 0, f"fresh interpreter failed: {result.stdout}{result.stderr}"
    assert "SPEC-LAZY-OK" in result.stdout


def test_get_workspace_aio_without_docker(tmp_path, monkeypatch):
    aio_mod = _aio_mod()

    def no_subprocess(argv, **kwargs):
        raise AssertionError("constructing the aio workspace touched a subprocess")

    monkeypatch.setattr(docker_mod, "subprocess", SimpleNamespace(run=no_subprocess))
    ws = get_workspace("aio", drive_root=str(tmp_path))
    assert isinstance(ws, aio_mod.AioWorkspace)
    assert ws._image == _IMAGE
    assert ws.session_id() == ws._name
    assert re.fullmatch(r"mo-aio-[0-9a-f]{12}", ws._name)
    assert re.fullmatch(r"[A-Za-z0-9_\-]{32,}", ws._api_key)


# --- Done When 3: the `docker run` argv contract -----------------------------


def test_aio_up_argv_contract(tmp_path, monkeypatch):
    aio_mod = _aio_mod()
    ws = aio_mod.AioWorkspace(image=_IMAGE, drive_root=str(tmp_path), ready_timeout_s=5)
    assert ws._run_env() == {"SANDBOX_API_KEY": ws._api_key}
    fake, _probe = _fake_up(monkeypatch, ws)

    run_calls = fake.argvs("run")
    assert len(run_calls) == 1
    argv = run_calls[0]
    assert _has_pair(argv, "-p", "127.0.0.1::8080")
    assert _has_pair(argv, "-e", "SANDBOX_API_KEY")
    assert not any(el.startswith("SANDBOX_API_KEY=") for el in argv)
    assert _has_pair(argv, "--label", "mo.sandbox=1")
    assert _has_pair(argv, "--label", "mo.backend=aio")
    assert argv[-1] == _IMAGE
    assert argv[-2] != "sh"
    assert "sleep infinity" not in argv
    assert "0.0.0.0" not in fake.all_elements()
    assert ws._api_key not in fake.all_elements()
    run_entry = [c for c in fake.calls if c["argv"][:1] == ["run"]][0]
    assert run_entry["kwargs"].get("env") == {"SANDBOX_API_KEY": ws._api_key}


def test_aio_browser_flag_variants(tmp_path):
    aio_mod = _aio_mod()
    argv = aio_mod.AioWorkspace(image=_IMAGE, drive_root=str(tmp_path))._run_args()
    assert not _has_pair(argv, "--security-opt", "seccomp=unconfined")
    assert _has_pair(argv, "-e", "DISABLE_BROWSER=true")
    assert _has_pair(argv, "-e", "DISABLE_VNC=true")
    assert _has_pair(argv, "-e", "DISABLE_JUPYTER=true")
    assert _has_pair(argv, "-e", "DISABLE_CODE_SERVER=true")

    argv_b = aio_mod.AioWorkspace(image=_IMAGE, drive_root=str(tmp_path), browser=True)._run_args()
    assert _has_pair(argv_b, "--security-opt", "seccomp=unconfined")
    assert not _has_pair(argv_b, "-e", "DISABLE_BROWSER=true")
    assert not _has_pair(argv_b, "-e", "DISABLE_VNC=true")
    assert _has_pair(argv_b, "-e", "DISABLE_JUPYTER=true")
    assert _has_pair(argv_b, "-e", "DISABLE_CODE_SERVER=true")


# --- Done When 4: readiness probe and fail-closed timeout --------------------


def test_aio_up_ready_probe_success(tmp_path, monkeypatch):
    aio_mod = _aio_mod()
    fake = _FakeDocker(port_stdout="[::1]:49152\n127.0.0.1:49153\n")
    probe = _FakeProbe(200)
    ws = aio_mod.AioWorkspace(image=_IMAGE, drive_root=str(tmp_path), ready_timeout_s=5)
    _fake_up(monkeypatch, ws, probe=probe, fake=fake)

    port_calls = fake.argvs("port")
    assert len(port_calls) == 1
    assert "8080/tcp" in port_calls[0]
    assert _CID in port_calls[0]

    assert probe.calls
    assert probe.calls[0]["url"] == "http://127.0.0.1:49153/v1/sandbox"
    assert probe.calls[0]["headers"].get("X-AIO-API-Key") == ws._api_key
    assert ws.api_url() == "http://127.0.0.1:49153"
    assert ws.api_headers() == {"X-AIO-API-Key": ws._api_key}
    assert ws.session_id() == _CID


def test_aio_up_timeout_fail_closed(tmp_path, monkeypatch):
    aio_mod = _aio_mod()
    fake = _FakeDocker()
    probe = _FakeProbe(503)
    ws = aio_mod.AioWorkspace(image=_IMAGE, drive_root=str(tmp_path), ready_timeout_s=0.5)
    monkeypatch.setattr(aio_mod.AioWorkspace, "_docker", fake)
    monkeypatch.setattr(aio_mod, "_http_status", probe)

    with pytest.raises(RuntimeError) as excinfo:
        ws.up()
    msg = str(excinfo.value)
    assert _IMAGE in msg
    assert "0.5" in msg
    assert "aio-log-tail" in msg
    assert ws._api_key not in msg
    logs_calls = fake.argvs("logs")
    assert logs_calls and "--tail" in logs_calls[0] and "40" in logs_calls[0] and _CID in logs_calls[0]
    rm_calls = fake.argvs("rm")
    assert rm_calls and _has_pair(rm_calls[0], "rm", "-f", _CID)


# --- Done When 5: spawn injects MO_AIO_URL / MO_AIO_API_KEY ------------------


def test_aio_spawn_env(tmp_path, monkeypatch):
    aio_mod = _aio_mod()
    ws = aio_mod.AioWorkspace(image=_IMAGE, drive_root=str(tmp_path), ready_timeout_s=5)
    _fake_up(monkeypatch, ws)

    captured = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = list(argv)
        captured["kwargs"] = kwargs
        return SimpleNamespace(returncode=7, stdout="spawn-out", stderr="spawn-err")

    monkeypatch.setattr(docker_mod, "subprocess", SimpleNamespace(run=fake_run))

    rc, out, err = ws.spawn(
        ["mini-ork", "probe"],
        stdin="prompt",
        timeout=5,
        env={"ZZ_AMBIENT_SENTINEL": "ambient-leak", "MO_SPEC_TOKEN": "tok"},
        cwd=None,
    )

    argv = captured["argv"]
    assert _has_pair(argv, "-e", "MO_AIO_URL")
    assert _has_pair(argv, "-e", "MO_AIO_API_KEY")
    assert _has_pair(argv, "-e", "MO_SPEC_TOKEN")
    assert not _has_pair(argv, "-e", "ZZ_AMBIENT_SENTINEL")
    assert not any("ambient-leak" in el for el in argv)
    child_env = captured["kwargs"]["env"]
    assert child_env["MO_AIO_URL"] == "http://127.0.0.1:8080"
    assert child_env["MO_AIO_API_KEY"] == ws._api_key
    assert (rc, out, err) == (7, "spawn-out", "spawn-err")


# --- Done When 6: fail-closed config parsing ---------------------------------


@pytest.mark.parametrize(
    ("value", "expect_browser"),
    [
        ("1", True),
        ("true", True),
        ("yes", True),
        ("on", True),
        ("0", False),
        ("false", False),
        ("no", False),
        ("off", False),
    ],
)
def test_aio_factory_browser_env(tmp_path, monkeypatch, value, expect_browser):
    _aio_mod()
    monkeypatch.setenv("MO_AIO_BROWSER", value)
    argv = get_workspace("aio", drive_root=str(tmp_path))._run_args()
    assert _has_pair(argv, "--security-opt", "seccomp=unconfined") == expect_browser
    assert _has_pair(argv, "-e", "DISABLE_BROWSER=true") == (not expect_browser)


def test_aio_factory_fail_closed(tmp_path, monkeypatch):
    _aio_mod()
    monkeypatch.setenv("MO_AIO_BROWSER", "maybe")
    with pytest.raises(RuntimeError) as bad_browser:
        get_workspace("aio", drive_root=str(tmp_path))
    assert "MO_AIO_BROWSER" in str(bad_browser.value)

    monkeypatch.delenv("MO_AIO_BROWSER", raising=False)
    monkeypatch.setenv("MO_AIO_READY_TIMEOUT", "soon")
    with pytest.raises(RuntimeError) as bad_timeout:
        get_workspace("aio", drive_root=str(tmp_path))
    assert "MO_AIO_READY_TIMEOUT" in str(bad_timeout.value)

    monkeypatch.setenv("MO_AIO_READY_TIMEOUT", "30")
    assert type(get_workspace("aio", drive_root=str(tmp_path))).__name__ == "AioWorkspace"

    monkeypatch.delenv("MO_AIO_READY_TIMEOUT", raising=False)
    with pytest.raises(RuntimeError) as no_drive:
        get_workspace("aio")
    assert "MO_SHARED_DRIVE_ROOT" in str(no_drive.value)


# --- Done When 7: the marker reaper reuses the docker reap -------------------


def test_aio_marker_reap(tmp_path, monkeypatch):
    import json

    import mini_ork.runtime.sandbox_reaper as reaper_mod

    issued = []

    def fake_run(argv):
        issued.append(list(argv))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(reaper_mod, "_run", fake_run)
    monkeypatch.setattr(reaper_mod.shutil, "which", lambda name: f"/usr/bin/{name}")

    marker = tmp_path / ".workspace-session.json"
    marker.write_text(
        json.dumps(
            {
                "backend": "aio",
                "session_id": "aio-cid-987",
                "created_at": "2026-11-29T00:00:00Z",
                "run_id": "aio-run",
            }
        ),
        encoding="utf-8",
    )

    reaped = reaper_mod.reap_by_marker(tmp_path)
    assert issued
    assert _has_pair(issued[0], "rm", "-f", "aio-cid-987")
    assert "aio-cid-987" in reaped


# --- hardening kickoff (2026-11-29): proxy-free probe, timeout, shm, pull -----


def test_aio_http_status_is_proxy_free(monkeypatch):
    """Done When 1: the probe opener installs a no-proxy handler and the request
    still targets 127.0.0.1 even with HTTP(S)_PROXY set."""
    aio_mod = _aio_mod()
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(var, "http://proxy.invalid:1")
    for var in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(var, raising=False)

    recorded = {"maps": [], "urls": []}

    class _RecordingProxyHandler(aio_mod.urllib.request.ProxyHandler):
        """A REAL ProxyHandler subclass that records the mapping it was built
        with, so the test asserts the no-proxy mapping through the handler the
        opener actually installs (not an object()-returning double)."""

        def __init__(self, *args, **kwargs):
            mapping = args[0] if args else kwargs.get("proxies", kwargs.get("mapping", {}))
            recorded["maps"].append(dict(mapping) if mapping else {})
            super().__init__(*args, **kwargs)

    class _FakeResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_open(self, fullurl, data=None, timeout=None, *args, **kwargs):
        recorded["urls"].append(fullurl.get_full_url())
        return _FakeResponse()

    monkeypatch.setattr(aio_mod.urllib.request, "ProxyHandler", _RecordingProxyHandler)
    monkeypatch.setattr(aio_mod.urllib.request.OpenerDirector, "open", fake_open)

    status = aio_mod._http_status(
        "http://127.0.0.1:6363/v1/sandbox", {"X-AIO-API-Key": "k"}, timeout=5.0
    )

    assert status == 200
    assert recorded["maps"] == [{}]
    assert recorded["urls"] == ["http://127.0.0.1:6363/v1/sandbox"]


def test_aio_http_status_returns_non_2xx_through_real_opener(monkeypatch):
    """Regression (reviewer): a 5xx probe response returns its status code through
    the REAL opener chain (HTTPErrorProcessor + HTTPDefaultErrorHandler), not a
    faked ``opener.open``. Before the fix the missing HTTPDefaultErrorHandler made
    ``opener.open()`` return None for non-2xx and ``with None`` raised TypeError."""
    aio_mod = _aio_mod()

    class _Fake503Response:
        code = 503
        msg = "Service Unavailable"
        headers = {}

        def info(self):
            return self.headers

        def read(self):
            return b""

        def readline(self):
            return b""

        def close(self):
            pass

    def fake_http_open(self, req):
        return _Fake503Response()

    monkeypatch.setattr(aio_mod.urllib.request.HTTPHandler, "http_open", fake_http_open)

    assert aio_mod._http_status(
        "http://127.0.0.1:6363/v1/sandbox", {"X-AIO-API-Key": "k"}, timeout=5.0
    ) == 503


@pytest.mark.parametrize("value", ["nan", "inf", "0", "-5"])
def test_aio_factory_rejects_nonfinite_ready_timeout(tmp_path, monkeypatch, value):
    """Done When 2: MO_AIO_READY_TIMEOUT must be finite and positive."""
    _aio_mod()
    monkeypatch.setenv("MO_AIO_READY_TIMEOUT", value)
    with pytest.raises(RuntimeError) as excinfo:
        get_workspace("aio", drive_root=str(tmp_path))
    assert "MO_AIO_READY_TIMEOUT" in str(excinfo.value)


def test_aio_factory_accepts_ready_timeout_30(tmp_path, monkeypatch):
    _aio_mod()
    monkeypatch.setenv("MO_AIO_READY_TIMEOUT", "30")
    ws = get_workspace("aio", drive_root=str(tmp_path))
    assert ws._ready_timeout_s == 30.0


@pytest.mark.parametrize("value", [float("nan"), float("inf"), 0.0, -5.0])
def test_aio_constructor_rejects_invalid_ready_timeout(tmp_path, value):
    """Done When 2: the constructor validates ready_timeout_s the same way."""
    aio_mod = _aio_mod()
    with pytest.raises(ValueError):
        aio_mod.AioWorkspace(image=_IMAGE, drive_root=str(tmp_path), ready_timeout_s=value)


def test_aio_browser_argv_adds_shared_memory(tmp_path):
    """Done When 3: browser=True adds --shm-size=2g; browser-off argv is unchanged."""
    aio_mod = _aio_mod()
    on = aio_mod.AioWorkspace(image=_IMAGE, drive_root=str(tmp_path), browser=True)._run_args()
    off = aio_mod.AioWorkspace(image=_IMAGE, drive_root=str(tmp_path), browser=False)._run_args()
    assert _has_pair(on, "--shm-size=2g")
    assert not any(str(t).startswith("--shm-size") for t in off)


class _PullFakeDocker:
    def __init__(self, *, inspect_rc=0, pull_rc=0, pull_stderr="pull-err\n"):
        self.calls = []
        self._inspect_rc = inspect_rc
        self._pull_rc = pull_rc
        self._pull_stderr = pull_stderr

    def __call__(self, *args, **kwargs):
        self.calls.append({"argv": list(args), "kwargs": kwargs})
        argv = list(args)
        head = argv[0] if argv else ""
        if head == "inspect":
            out = '{"Id": "present"}' if self._inspect_rc == 0 else ""
            return SimpleNamespace(returncode=self._inspect_rc, stdout=out, stderr="")
        if head == "pull":
            out = "Pulled" if self._pull_rc == 0 else ""
            err = self._pull_stderr if self._pull_rc else ""
            return SimpleNamespace(returncode=self._pull_rc, stdout=out, stderr=err)
        if head == "info":
            out = "27.0.1\n"
        elif head == "run":
            out = f"{_CID}\n"
        elif head == "port":
            out = "127.0.0.1:49153\n"
        else:
            out = ""
        return SimpleNamespace(returncode=0, stdout=out, stderr="")


def test_aio_up_pulls_absent_image_before_run(tmp_path, monkeypatch):
    """Done When 4: an absent image (``docker image inspect`` rc 1) triggers pull
    (timeout 1800) before run."""
    aio_mod = _aio_mod()
    fake = _PullFakeDocker(inspect_rc=1, pull_rc=0)
    ws = aio_mod.AioWorkspace(image=_IMAGE, drive_root=str(tmp_path), ready_timeout_s=5)
    _fake_up(monkeypatch, ws, fake=fake)

    heads = [c["argv"][0] for c in fake.calls]
    assert "pull" in heads and "run" in heads
    assert heads.index("pull") < heads.index("run")
    pull_call = next(c for c in fake.calls if c["argv"][0] == "pull")
    assert pull_call["kwargs"].get("timeout") == 1800
    inspect_calls = [c for c in fake.calls if c["argv"][:1] == ["inspect"]]
    assert len(inspect_calls) == 1
    assert inspect_calls[0]["argv"][1] == _IMAGE
    assert inspect_calls[0]["kwargs"].get("timeout") == 30


def test_aio_up_skips_pull_when_image_present(tmp_path, monkeypatch):
    """Done When 4: a present image (``docker image inspect`` rc 0) skips the pull."""
    aio_mod = _aio_mod()
    fake = _PullFakeDocker(inspect_rc=0)
    ws = aio_mod.AioWorkspace(image=_IMAGE, drive_root=str(tmp_path), ready_timeout_s=5)
    _fake_up(monkeypatch, ws, fake=fake)
    assert not any(c["argv"][0] == "pull" for c in fake.calls)


def test_aio_up_failed_pull_raises_naming_image(tmp_path, monkeypatch):
    """Done When 4: a failed pull raises RuntimeError naming the image and stderr,
    with no docker run issued and the API key never in the message."""
    aio_mod = _aio_mod()
    fake = _PullFakeDocker(inspect_rc=1, pull_rc=1, pull_stderr="pull-err-42\n")
    ws = aio_mod.AioWorkspace(image=_IMAGE, drive_root=str(tmp_path), ready_timeout_s=5)
    monkeypatch.setattr(aio_mod.AioWorkspace, "_docker", fake)
    monkeypatch.setattr(aio_mod, "_http_status", _FakeProbe(200))

    with pytest.raises(RuntimeError) as excinfo:
        ws.up()
    msg = str(excinfo.value)
    assert _IMAGE in msg
    assert "pull-err-42" in msg
    assert ws._api_key not in msg
    assert not any(c["argv"][0] == "run" for c in fake.calls)


def test_aio_up_pull_timeout_raises_naming_image(tmp_path, monkeypatch):
    """Done When 4: a pull that exceeds _PULL_TIMEOUT_S raises RuntimeError naming
    the image (never subprocess.TimeoutExpired leaking out of _docker)."""
    aio_mod = _aio_mod()

    class _TimeoutPullDocker(_PullFakeDocker):
        def __call__(self, *args, **kwargs):
            if args and args[0] == "pull":
                self.calls.append({"argv": list(args), "kwargs": kwargs})
                raise subprocess.TimeoutExpired(["docker", "pull"], 1800)
            return super().__call__(*args, **kwargs)

    fake = _TimeoutPullDocker(inspect_rc=1)
    ws = aio_mod.AioWorkspace(image=_IMAGE, drive_root=str(tmp_path), ready_timeout_s=5)
    monkeypatch.setattr(aio_mod.AioWorkspace, "_docker", fake)
    monkeypatch.setattr(aio_mod, "_http_status", _FakeProbe(200))

    with pytest.raises(RuntimeError) as excinfo:
        ws.up()
    msg = str(excinfo.value)
    assert _IMAGE in msg
    assert "1800" in msg
    assert ws._api_key not in msg
    assert not any(c["argv"][0] == "run" for c in fake.calls)


def test_aio_up_override_lives_in_aio_not_docker():
    """Contract 4: the pull-timeout constant and up() override live in aio.py only."""
    aio_mod = _aio_mod()
    assert "up" in vars(aio_mod.AioWorkspace)
    assert aio_mod._PULL_TIMEOUT_S == 1800
    assert not hasattr(docker_mod, "_PULL_TIMEOUT_S")
