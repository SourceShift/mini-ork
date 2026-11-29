"""Tenki (Luxor) node provider against a fake ``tenki_sandbox`` SDK.

The fake is installed with ``monkeypatch.setitem(sys.modules, "tenki_sandbox",
…)``. The live counterpart is ``scripts/smoke_sandbox_node.py --provider tenki``
(not yet run); these pin the adapter's own decisions.
"""
from __future__ import annotations

import importlib
import sys
import time
import types

import pytest

from mini_ork.remote.providers import sandbox_node as sn
from mini_ork.remote.providers.base import ProviderUnavailableError


# --- the fake `tenki_sandbox` SDK ------------------------------------------------


class SessionNotFoundError(Exception):
    pass


class SessionTerminatedError(Exception):
    pass


class CommandResult:
    def __init__(self, exit_code=0, stdout=b"", stderr=b"", timed_out=False):
        self.exit_code, self.stdout = exit_code, stdout
        self.stderr, self.timed_out = stderr, timed_out


class SandboxInfo:
    def __init__(self, sid, name, state, metadata=None, tags=None):
        self.id, self.name, self.state = sid, name, state
        self.metadata, self.tags = dict(metadata or {}), list(tags or [])


class ExposedPort:
    def __init__(self, url):
        self.url = url


class FakeFS:
    def __init__(self, rec):
        self._rec = rec

    def write_bytes(self, path, data):
        if self._rec.get("write_raises") is not None:
            raise self._rec["write_raises"]
        self._rec["writes"].append((path, bytes(data)))

    def read_bytes(self, path):
        if self._rec.get("read_raises") is not None:
            raise self._rec["read_raises"]
        self._rec["reads"].append(path)
        return self._rec.get("fs_store", {}).get(path, b"")


class FakeSandbox:
    def __init__(self, rec, sid, name="sb", state="running", metadata=None,
                 tags=None):
        self._rec = rec
        self.id, self.name = sid, name
        self._state = state
        self._metadata = dict(metadata or {})
        self._tags = list(tags or [])
        self.fs = FakeFS(rec)

    @property
    def info(self):
        return SandboxInfo(self.id, self.name, self._state,
                           dict(self._metadata), list(self._tags))

    def wait_ready(self, timeout=None):
        self._rec["wait_ready"].append((self.id, timeout))
        if self._rec.get("wait_ready_raises") is not None:
            raise self._rec["wait_ready_raises"]

    def exec(self, *argv, cwd=None, env=None, timeout=None, input=None):
        self._rec["execs"].append({"id": self.id, "argv": argv, "timeout": timeout})
        if self._rec.get("exec_raises") is not None:
            raise self._rec["exec_raises"]
        text = " ".join(str(a) for a in argv)
        if 'printf %s "$HOME"' in text:
            return CommandResult(0, b"/home/tenki", b"", False)
        if self._rec.get("exec_result") is not None:
            return self._rec["exec_result"]
        return CommandResult(0, b"", b"", False)

    def expose_port(self, port):
        if self._rec.get("expose_raises") is not None:
            raise self._rec["expose_raises"]
        self._rec["exposed"].append((self.id, port))
        return ExposedPort(self._rec.get("port_url") or f"https://sb-{port}.gen.tenki.sh")

    def close(self):
        self._rec["closes"].append(self.id)
        if self._rec.get("close_raises") is not None:
            raise self._rec["close_raises"]


def new_rec():
    return {"clients": [], "creates": [], "sandboxes": [], "wait_ready": [],
            "execs": [], "exposed": [], "closes": [], "lists": [],
            "list_workspaces": [], "writes": [], "reads": []}


def make_tenki_fake(rec):
    module = types.ModuleType("tenki_sandbox")
    module.SessionNotFoundError = SessionNotFoundError
    module.SessionTerminatedError = SessionTerminatedError

    class Client:
        def __init__(self, *, auth_token=None, api_key=None, base_url=None):
            rec["clients"].append({"auth_token": auth_token, "api_key": api_key,
                                   "base_url": base_url})

        def create(self, **kwargs):
            rec["creates"].append(dict(kwargs))
            sandbox = FakeSandbox(rec, f"sb-{len(rec['creates'])}",
                                  name=str(kwargs.get("name") or ""),
                                  metadata=dict(kwargs.get("metadata") or {}),
                                  tags=list(kwargs.get("tags") or []))
            rec["sandboxes"].append(sandbox)
            return sandbox

        def get(self, sandbox_id):
            if rec.get("get_raises") is not None:
                raise rec["get_raises"]
            for sandbox in rec["sandboxes"]:
                if sandbox.id == sandbox_id:
                    return sandbox
            raise SessionNotFoundError(sandbox_id)

        def list(self, *, tags=None, include_terminated=False, workspace_id=None):
            rec["lists"].append(list(tags or []))
            rec["list_workspaces"].append(workspace_id)
            source = rec["list_result"] if "list_result" in rec else rec["sandboxes"]
            return list(source)

    module.Client = Client
    return module


class ProfileStub:
    def __init__(self, provider="tenki", provider_options=None, image=None,
                 setup="", setup_timeout_s=900.0, env=None, network="full",
                 allow_domains=None, resources=None):
        self.provider = provider
        self.provider_options = dict(provider_options or {})
        self.image = image
        self.setup = setup
        self.setup_timeout_s = setup_timeout_s
        self.env = dict(env or {})
        self.network = network
        self.allow_domains = list(allow_domains or [])
        self.resources = dict(resources or {}) if resources else None


def tenki_mod():
    return importlib.import_module("mini_ork.remote.providers.tenki")


def install_tenki(monkeypatch, rec):
    monkeypatch.setitem(sys.modules, "tenki_sandbox", make_tenki_fake(rec))


def seal_vault(monkeypatch):
    import mini_ork.dispatch.vault as vault

    class _EmptyVault:
        def resolve(self, key):
            return ""

    monkeypatch.setattr(vault, "vault_environment", lambda env=None: _EmptyVault())


# --- the probes -----------------------------------------------------------------


def test_fake_sandbox_info_is_not_callable():
    rec = new_rec()
    fake = FakeSandbox(rec, "sb-pin")
    with pytest.raises(TypeError):
        fake.info()


def test_spawn_wait_false_tags_metadata_disk_ttl(monkeypatch):
    rec = new_rec()
    install_tenki(monkeypatch, rec)
    provider = tenki_mod().TenkiProvider()
    handle = provider.spawn_sandbox(run_id="Run-MIX-Case",
                                    profile=ProfileStub(image="ubuntu-24.04"),
                                    env={"TENKI_API_KEY": "tk-spawn"})
    kwargs = rec["creates"][0]
    assert kwargs["wait"] is False
    assert kwargs["name"] == "mo-run-mix-case"
    assert kwargs["image"] == "ubuntu-24.04"
    assert kwargs["disk_size_gb"] == 20
    assert kwargs["max_duration"] == 21600
    assert kwargs["allow_inbound"] is True
    metadata = kwargs["metadata"]
    assert metadata["mo.run"] == "Run-MIX-Case" and metadata["mo.provider"] == "tenki"
    assert metadata["mo.sandbox"] == "1" and metadata["mo.created"].isdigit()
    tags = kwargs["tags"]
    assert all(t == t.lower() for t in tags)
    assert set(tags) == {"mo.sandbox", "mo.provider:tenki", "mo.run:run-mix-case"}
    assert rec["wait_ready"] and rec["wait_ready"][0][0] == handle.id
    assert float(rec["wait_ready"][0][1]) == 180.0


def test_full_boot_endpoint_and_start_command(monkeypatch):
    rec = new_rec()
    install_tenki(monkeypatch, rec)
    provider = tenki_mod().TenkiProvider()
    monkeypatch.setattr(sn, "engine_archive", lambda root: ("sha9999", b"tar"))
    monkeypatch.setattr(sn, "http_ok", lambda url, headers, timeout=10.0: True)
    node = provider.create(run_id="run-boot", profile=ProfileStub(),
                           env={"TENKI_API_KEY": "tk-boot"}, engine_root=".")
    assert node.url == "https://sb-7091.gen.tenki.sh"
    assert node.headers == {} and node.provider == "tenki"
    assert rec["exposed"] and rec["exposed"][0][1] == 7091
    assert any("--bind 0.0.0.0 --edge-tls" in " ".join(str(a) for a in e["argv"])
               for e in rec["execs"])


def test_luxor_key_alone_wins_over_tenki_key(monkeypatch):
    rec = new_rec()
    install_tenki(monkeypatch, rec)
    provider = tenki_mod().TenkiProvider()
    provider.spawn_sandbox(run_id="run-lx1", profile=ProfileStub(),
                           env={"LUXOR_API_KEY": "lx-1", "TENKI_API_KEY": "tk-2"})
    used = rec["clients"][0]
    assert "lx-1" in (used["api_key"], used["auth_token"])
    assert "tk-2" not in (used["api_key"], used["auth_token"])
    provider.spawn_sandbox(run_id="run-lx2", profile=ProfileStub(),
                           env={"LUXOR_API_KEY": "lx-only"})
    used2 = rec["clients"][1]
    assert "lx-only" in (used2["api_key"], used2["auth_token"])


def test_reap_with_only_luxor_key_still_sweeps(monkeypatch):
    rec = new_rec()
    install_tenki(monkeypatch, rec)
    provider = tenki_mod().TenkiProvider()
    now = int(time.time())
    paused_old = FakeSandbox(rec, "sb-old", state="paused",
                             metadata={"mo.sandbox": "1", "mo.provider": "tenki",
                                       "mo.run": "run-x", "mo.created": str(now - 999999)})
    rec["list_result"] = [paused_old]
    reaped = provider.reap(max_age_s=600, dry_run=False, env={"LUXOR_API_KEY": "lx-reap"})
    assert reaped == ["sb-old"] and rec["closes"] == ["sb-old"]


def test_reap_with_only_tenki_auth_token_uses_auth_token_kwarg(monkeypatch):
    rec = new_rec()
    install_tenki(monkeypatch, rec)
    provider = tenki_mod().TenkiProvider()
    now = int(time.time())
    paused_old = FakeSandbox(rec, "sb-tok", state="paused",
                             metadata={"mo.sandbox": "1", "mo.provider": "tenki",
                                       "mo.run": "run-x", "mo.created": str(now - 999999)})
    rec["list_result"] = [paused_old]
    reaped = provider.reap(max_age_s=600, dry_run=False, env={"TENKI_AUTH_TOKEN": "tok-only"})
    assert reaped == ["sb-tok"] and rec["closes"] == ["sb-tok"]
    used = rec["clients"][0]
    assert used["auth_token"] == "tok-only" and used["api_key"] is None


def test_no_key_at_all_names_all_four_variables(monkeypatch):
    rec = new_rec()
    install_tenki(monkeypatch, rec)
    seal_vault(monkeypatch)
    provider = tenki_mod().TenkiProvider()
    with pytest.raises(ProviderUnavailableError) as excinfo:
        provider.spawn_sandbox(run_id="run-nokey", profile=ProfileStub(), env={})
    message = str(excinfo.value)
    for name in ("LUXOR_API_KEY", "LUXOR_AUTH_TOKEN", "TENKI_API_KEY", "TENKI_AUTH_TOKEN"):
        assert name in message
    assert rec["creates"] == []


def test_timed_out_exec_maps_to_124(monkeypatch):
    rec = new_rec()
    install_tenki(monkeypatch, rec)
    provider = tenki_mod().TenkiProvider()
    handle = provider.spawn_sandbox(run_id="run-t", profile=ProfileStub(),
                                    env={"TENKI_API_KEY": "tk-t"})
    rec["exec_result"] = CommandResult(0, b"partial\xff", b"err", timed_out=True)
    rc, out = handle.run("sleep 999", timeout=45)
    assert rc == 124
    assert "partial" in out and "err" in out and "�" in out
    assert rec["execs"][-1]["argv"][:2] == ("bash", "-lc")
    assert rec["execs"][-1]["timeout"] == 45


def test_paused_sandbox_not_alive_but_still_swept(monkeypatch):
    rec = new_rec()
    install_tenki(monkeypatch, rec)
    provider = tenki_mod().TenkiProvider()
    now = int(time.time())
    paused_old = FakeSandbox(rec, "sb-paused", state="paused",
                             metadata={"mo.sandbox": "1", "mo.provider": "tenki",
                                       "mo.run": "run-p", "mo.created": str(now - 999999)})
    running_fresh = FakeSandbox(rec, "sb-live", state="running",
                                metadata={"mo.sandbox": "1", "mo.provider": "tenki",
                                          "mo.run": "run-p", "mo.created": str(now)})
    rec["list_result"] = [paused_old, running_fresh]
    env = {"TENKI_API_KEY": "tk-list"}
    handles = list(provider.list_sandboxes(env))
    assert len(handles) == 2
    assert not handles[0].alive() and handles[1].alive()
    assert set(rec["lists"][0]) == {"mo.sandbox", "mo.provider:tenki"}
    reaped = provider.reap(max_age_s=600, dry_run=False, env=env)
    assert reaped == ["sb-paused"] and rec["closes"] == ["sb-paused"]


def test_find_ignores_tag_match_with_different_metadata(monkeypatch):
    rec = new_rec()
    install_tenki(monkeypatch, rec)
    provider = tenki_mod().TenkiProvider()
    env = {"TENKI_API_KEY": "tk-find"}
    other = FakeSandbox(rec, "sb-other",
                        metadata={"mo.sandbox": "1", "mo.provider": "tenki",
                                  "mo.run": "Run-OTHER", "mo.created": "1"})
    match = FakeSandbox(rec, "sb-match",
                        metadata={"mo.sandbox": "1", "mo.provider": "tenki",
                                  "mo.run": "Run-Find", "mo.created": "2"})
    rec["list_result"] = [other, match]
    found = provider.find_run_sandbox(run_id="Run-Find", env=env)
    assert found is not None and found.id == "sb-match"
    assert set(rec["lists"][0]) == {"mo.sandbox", "mo.provider:tenki", "mo.run:run-find"}
    rec["list_result"] = [other]
    assert provider.find_run_sandbox(run_id="Run-Find", env=env) is None


def test_find_run_sandbox_truncates_long_run_id(monkeypatch):
    rec = new_rec()
    install_tenki(monkeypatch, rec)
    provider = tenki_mod().TenkiProvider()
    env = {"TENKI_API_KEY": "tk-long"}
    long_run = "run-" + "x" * 80
    handle = provider.spawn_sandbox(run_id=long_run, profile=ProfileStub(), env=env)
    assert len(handle.labels["mo.run"]) == 63
    assert provider.find_run_sandbox(run_id=long_run, env=env).id == handle.id


def test_base_url_env_fallback_reaches_lookups(monkeypatch):
    rec = new_rec()
    install_tenki(monkeypatch, rec)
    provider = tenki_mod().TenkiProvider()
    env = {"TENKI_API_KEY": "tk-url", "TENKI_BASE_URL": "https://api.example.com"}
    provider.list_sandboxes(env)
    provider.find_run_sandbox(run_id="run-x", env=env)
    provider.get_sandbox("sb-1", env=env)
    assert rec["clients"] and all(c["base_url"] == "https://api.example.com"
                                  for c in rec["clients"])


def test_workspace_env_reaches_create_and_list(monkeypatch):
    rec = new_rec()
    install_tenki(monkeypatch, rec)
    provider = tenki_mod().TenkiProvider()
    env = {"TENKI_API_KEY": "tk-ws", "LUXOR_WORKSPACE_ID": "ws_1"}
    provider.spawn_sandbox(run_id="run-ws", profile=ProfileStub(), env=env)
    assert rec["creates"][0]["workspace_id"] == "ws_1"
    provider.find_run_sandbox(run_id="run-ws", env=env)
    provider.list_sandboxes(env)
    assert rec["list_workspaces"] == ["ws_1", "ws_1"]


def test_luxor_base_url_and_workspace_take_precedence(monkeypatch):
    rec = new_rec()
    install_tenki(monkeypatch, rec)
    provider = tenki_mod().TenkiProvider()
    env = {"TENKI_API_KEY": "tk-pre",
           "LUXOR_BASE_URL": "https://lux.example.com",
           "TENKI_BASE_URL": "https://ten.example.com",
           "LUXOR_WORKSPACE_ID": "ws_lux", "TENKI_WORKSPACE_ID": "ws_ten"}
    provider.spawn_sandbox(run_id="run-pre", profile=ProfileStub(), env=env)
    assert rec["clients"][0]["base_url"] == "https://lux.example.com"
    assert rec["creates"][0]["workspace_id"] == "ws_lux"
    fb = {"TENKI_API_KEY": "tk-fb", "TENKI_BASE_URL": "https://ten.example.com",
          "TENKI_WORKSPACE_ID": "ws_fb"}
    provider.spawn_sandbox(run_id="run-fb", profile=ProfileStub(), env=fb)
    assert rec["clients"][1]["base_url"] == "https://ten.example.com"
    assert rec["creates"][1]["workspace_id"] == "ws_fb"


@pytest.mark.parametrize("option,var_names", [
    ("workspace_id", ("LUXOR_WORKSPACE_ID", "TENKI_WORKSPACE_ID")),
    ("base_url", ("LUXOR_BASE_URL", "TENKI_BASE_URL")),
])
def test_inline_connection_options_rejected_naming_env_var(monkeypatch, option, var_names):
    rec = new_rec()
    install_tenki(monkeypatch, rec)
    provider = tenki_mod().TenkiProvider()
    with pytest.raises(ProviderUnavailableError) as excinfo:
        provider.spawn_sandbox(run_id="run-inline",
                               profile=ProfileStub(provider_options={option: "x"}),
                               env={"TENKI_API_KEY": "tk-inline"})
    assert any(name in str(excinfo.value) for name in var_names)
    assert rec["creates"] == []


def test_handle_wraps_sdk_errors(monkeypatch):
    rec = new_rec()
    install_tenki(monkeypatch, rec)
    provider = tenki_mod().TenkiProvider()
    handle = provider.spawn_sandbox(run_id="run-wrap", profile=ProfileStub(),
                                    env={"TENKI_API_KEY": "tk-wrap"})
    rec["exec_raises"] = RuntimeError("boom exec")
    with pytest.raises(ProviderUnavailableError):
        handle.run("true", timeout=5)
    with pytest.raises(ProviderUnavailableError):
        handle.home()
    with pytest.raises(ProviderUnavailableError):
        handle.start_background("true")
    rec["write_raises"] = RuntimeError("boom write")
    with pytest.raises(ProviderUnavailableError):
        handle.upload(b"z", "/f")
    rec["expose_raises"] = RuntimeError("boom expose")
    with pytest.raises(ProviderUnavailableError):
        handle.endpoint(7091)


def test_download_stays_raw(monkeypatch):
    rec = new_rec()
    install_tenki(monkeypatch, rec)
    provider = tenki_mod().TenkiProvider()
    handle = provider.spawn_sandbox(run_id="run-raw", profile=ProfileStub(),
                                    env={"TENKI_API_KEY": "tk-raw"})
    rec["read_raises"] = RuntimeError("boom read")
    with pytest.raises(RuntimeError):
        handle.download("/f")


def test_start_background_uses_setsid_nohup_redirects(monkeypatch):
    rec = new_rec()
    install_tenki(monkeypatch, rec)
    provider = tenki_mod().TenkiProvider()
    handle = provider.spawn_sandbox(run_id="run-bg", profile=ProfileStub(),
                                    env={"TENKI_API_KEY": "tk-bg"})
    handle.start_background("mycmd --x")
    last = rec["execs"][-1]
    assert last["argv"][0] == "bash" and last["argv"][1] == "-lc"
    script = last["argv"][2]
    assert "setsid nohup" in script
    assert "</dev/null" in script and ">/dev/null 2>&1 &" in script
    assert "mycmd --x" in script and last["timeout"] == 60


def test_failure_after_create_closes_the_sandbox(monkeypatch):
    rec = new_rec()
    install_tenki(monkeypatch, rec)
    rec["wait_ready_raises"] = RuntimeError("not ready")
    provider = tenki_mod().TenkiProvider()
    with pytest.raises(ProviderUnavailableError):
        provider.spawn_sandbox(run_id="run-f", profile=ProfileStub(),
                               env={"TENKI_API_KEY": "tk-f"})
    assert len(rec["creates"]) == 1
    assert rec["closes"] == [rec["sandboxes"][0].id]


def test_gone_errors_on_get_and_close_mean_gone(monkeypatch):
    rec = new_rec()
    install_tenki(monkeypatch, rec)
    provider = tenki_mod().TenkiProvider()
    env = {"TENKI_API_KEY": "tk-gone"}
    rec["get_raises"] = SessionNotFoundError("x")
    assert provider.get_sandbox("sb-1", env=env) is None
    rec["get_raises"] = SessionTerminatedError("x")
    assert provider.get_sandbox("sb-1", env=env) is None
    rec["get_raises"] = None
    handle = provider.spawn_sandbox(run_id="run-g", profile=ProfileStub(), env=env)
    rec["close_raises"] = SessionTerminatedError("already gone")
    handle.delete(wait=False)
    rec["close_raises"] = None
    handle.delete(wait=False)
    assert rec["closes"] == [handle.id, handle.id]


def test_resources_and_allowlist_map_to_create_kwargs(monkeypatch):
    rec = new_rec()
    install_tenki(monkeypatch, rec)
    provider = tenki_mod().TenkiProvider()
    env = {"TENKI_API_KEY": "tk-res"}
    profile = ProfileStub(resources={"cpus": 2, "memory": "4g", "disk": "30g"},
                          network="allowlist", allow_domains=["a.io", "b.io"])
    provider.spawn_sandbox(run_id="run-res", profile=profile, env=env)
    kwargs = rec["creates"][0]
    assert kwargs["cpu_cores"] == 2 and isinstance(kwargs["cpu_cores"], int)
    assert kwargs["memory_mb"] == 4096
    assert kwargs["disk_size_gb"] == 30
    assert kwargs["allow_outbound"] is True
    assert kwargs["allow_domains"] == ["a.io", "b.io"]
    provider.spawn_sandbox(run_id="run-def", profile=ProfileStub(), env=env)
    defaults = rec["creates"][1]
    assert defaults["disk_size_gb"] == 20 and defaults["max_duration"] == 21600
    with pytest.raises(ProviderUnavailableError):
        provider.spawn_sandbox(run_id="run-bad",
                               profile=ProfileStub(network="allowlist", allow_domains=[]),
                               env=env)
    with pytest.raises(ProviderUnavailableError):
        provider.spawn_sandbox(run_id="run-unk",
                               profile=ProfileStub(provider_options={"bogus": 1}), env=env)


def test_handle_home_files_and_labels(monkeypatch):
    rec = new_rec()
    install_tenki(monkeypatch, rec)
    provider = tenki_mod().TenkiProvider()
    handle = provider.spawn_sandbox(run_id="run-fs", profile=ProfileStub(),
                                    env={"TENKI_API_KEY": "tk-fs"})
    assert handle.home() == "/home/tenki" == handle.home()
    printfs = [e for e in rec["execs"]
               if 'printf %s "$HOME"' in " ".join(str(a) for a in e["argv"])]
    assert len(printfs) == 1
    handle.upload(b"zz", "/home/tenki/f")
    assert rec["writes"] == [("/home/tenki/f", b"zz")]
    rec["fs_store"] = {"/home/tenki/f": b"zz"}
    assert handle.download("/home/tenki/f") == b"zz"
    labels = dict(handle.labels)
    assert labels["mo.provider"] == "tenki" and labels["mo.run"] == "run-fs"
