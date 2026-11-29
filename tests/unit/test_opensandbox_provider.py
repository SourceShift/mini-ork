"""OpenSandbox node provider against a fake ``opensandbox`` SDK (no network).

The fake is installed with ``monkeypatch.setitem(sys.modules, "opensandbox", …)``
and the submodules the kickoff names (``opensandbox.sync.sandbox``,
``opensandbox.sync.manager``, ``opensandbox.models.sandboxes``,
``opensandbox.models.execd``, ``opensandbox.config.connection_sync``). The live
counterpart is ``scripts/smoke_sandbox_node.py --provider opensandbox`` (not yet
run); these pin the adapter's own decisions.
"""
from __future__ import annotations

import importlib
import os
import shlex
import subprocess
import sys
import time
import types
from datetime import timedelta
from types import SimpleNamespace

import pytest

from mini_ork.remote.providers import sandbox_node as sn
from mini_ork.remote.providers.base import ProviderSecretMissing, ProviderUnavailableError


# --- the fake `opensandbox` SDK ------------------------------------------------


class _Text:
    def __init__(self, text):
        self.text = text


def _execution(exit_code, stdout=(), stderr=(), error=None):
    return SimpleNamespace(
        exit_code=exit_code,
        logs=SimpleNamespace(stdout=[_Text(v) for v in stdout],
                             stderr=[_Text(v) for v in stderr]),
        error=error,
    )


def new_rec():
    return {"creates": [], "connects": [], "lists": [], "filters": [],
            "runs": [], "kills": [], "writes": [], "reads": [], "endpoints": [],
            "connections": [], "exec_queue": [], "home_probes": 0}


class FakeFiles:
    def __init__(self, rec, sandbox):
        self._rec = rec
        self._sandbox = sandbox

    def write_file(self, path, data, mode=0o600, **kwargs):
        self._rec["writes"].append((self._sandbox.id, path, bytes(data), mode))
        self._rec.setdefault("store", {})[path] = bytes(data)

    def read_bytes(self, path):
        self._rec["reads"].append((self._sandbox.id, path))
        return self._rec.setdefault("store", {}).get(path, b"")


class FakeCommands:
    def __init__(self, rec, sandbox):
        self._rec = rec
        self._sandbox = sandbox

    def run(self, command, opts=None, **kwargs):
        self._rec["runs"].append((self._sandbox.id, command, opts))
        if "printf" in command and "$HOME" in command:
            self._rec["home_probes"] += 1
            return _execution(0, ["/root"])
        if self._rec["exec_queue"]:
            return self._rec["exec_queue"].pop(0)
        return _execution(0)


class FakeSandbox:
    def __init__(self, rec, sid, metadata=None, state="Running"):
        self._rec = rec
        self.id = sid
        self._metadata = dict(metadata or {})
        self.state = state
        self.kill_exc = None
        self.files = FakeFiles(rec, self)
        self.commands = FakeCommands(rec, self)

    def get_info(self):
        return SimpleNamespace(id=self.id,
                               status=SimpleNamespace(state=self.state),
                               metadata=dict(self._metadata))

    def get_endpoint(self, port):
        self._rec["endpoints"].append((self.id, port))
        return SimpleNamespace(endpoint=self._rec.get("endpoint_text",
                                                      "localhost:8080/proxy/7091"),
                               headers=dict(self._rec.get("endpoint_headers",
                                                          {"X-EXECD-ACCESS-TOKEN": "t"})))

    def kill(self):
        self._rec["kills"].append(self.id)
        if self.kill_exc is not None:
            raise self.kill_exc


class FakeManager:
    def __init__(self, rec):
        self._rec = rec

    def list_sandbox_infos(self, *args, **kwargs):
        self._rec["lists"].append((args, dict(kwargs)))
        return SimpleNamespace(sandbox_infos=list(self._rec.get("list_infos", [])))


def make_opensandbox_fake(rec):
    class ConnectionConfigSync:
        def __init__(self, **kwargs):
            rec["connections"].append(dict(kwargs))
            for key, value in kwargs.items():
                setattr(self, key, value)

    class RunCommandOpts:
        def __init__(self, **kwargs):
            self.background = bool(kwargs.get("background", False))
            self.working_directory = kwargs.get("working_directory")
            self.timeout = kwargs.get("timeout")
            self.envs = kwargs.get("envs")

    class SandboxFilter:
        def __init__(self, **kwargs):
            rec["filters"].append(dict(kwargs))
            self.metadata = dict(kwargs.get("metadata") or {})
            self.states = kwargs.get("states")
            self.page = kwargs.get("page", 1)
            self.page_size = kwargs.get("page_size", 100)

    class SandboxSync:
        @classmethod
        def create(cls, image=None, **kwargs):
            rec["creates"].append({"image": image, **kwargs})
            sandbox = FakeSandbox(rec, "sb-1", metadata=kwargs.get("metadata"))
            rec["created_sandbox"] = sandbox
            return sandbox

        @classmethod
        def connect(cls, sandbox_id=None, **kwargs):
            rec["connects"].append({"sandbox_id": sandbox_id, **kwargs})
            if rec.get("connect_error") is not None:
                raise rec["connect_error"]
            return FakeSandbox(rec, str(sandbox_id))

    class SandboxManagerSync:
        @classmethod
        def create(cls, *args, **kwargs):
            return FakeManager(rec)

    def new_module(name):
        module = types.ModuleType(name)
        module.__path__ = []
        return module

    connection_mod = new_module("opensandbox.config.connection_sync")
    connection_mod.ConnectionConfigSync = ConnectionConfigSync
    sandbox_mod = new_module("opensandbox.sync.sandbox")
    sandbox_mod.SandboxSync = SandboxSync
    manager_mod = new_module("opensandbox.sync.manager")
    manager_mod.SandboxManagerSync = SandboxManagerSync
    sandboxes_mod = new_module("opensandbox.models.sandboxes")
    sandboxes_mod.SandboxFilter = SandboxFilter
    execd_mod = new_module("opensandbox.models.execd")
    execd_mod.RunCommandOpts = RunCommandOpts
    return {
        "opensandbox": new_module("opensandbox"),
        "opensandbox.config": new_module("opensandbox.config"),
        "opensandbox.config.connection_sync": connection_mod,
        "opensandbox.sync": new_module("opensandbox.sync"),
        "opensandbox.sync.sandbox": sandbox_mod,
        "opensandbox.sync.manager": manager_mod,
        "opensandbox.models": new_module("opensandbox.models"),
        "opensandbox.models.sandboxes": sandboxes_mod,
        "opensandbox.models.execd": execd_mod,
    }


def install_opensandbox(monkeypatch, rec):
    for name, module in make_opensandbox_fake(rec).items():
        monkeypatch.setitem(sys.modules, name, module)
    # A module imported by an earlier test may hold stale references.
    sys.modules.pop("mini_ork.remote.providers.opensandbox", None)
    return importlib.import_module("mini_ork.remote.providers.opensandbox")


class ProfileStub:
    def __init__(self, provider="opensandbox", provider_options=None, image=None,
                 setup="", setup_timeout_s=900.0, env=None, network="full",
                 resources=None):
        self.provider = provider
        self.provider_options = dict(provider_options or {})
        self.image = image
        self.setup = setup
        self.setup_timeout_s = setup_timeout_s
        self.env = dict(env or {})
        self.network = network
        self.resources = dict(resources or {}) if resources else None


# --- the probes -----------------------------------------------------------------


def test_spawn_uses_labels_ttl_image_and_resources(monkeypatch):
    rec = new_rec()
    mod = install_opensandbox(monkeypatch, rec)
    handle = mod.OpenSandboxProvider().spawn_sandbox(
        run_id="run-" + "x" * 80, profile=ProfileStub(
            image="quay.io/example/img:1", env={"FOO": "bar"},
            resources={"cpus": 2, "memory": "4g"}),
        env={"OPEN_SANDBOX_DOMAIN": "localhost:8080"})
    create = rec["creates"][0]
    assert create["image"] == "quay.io/example/img:1"
    assert create["timeout"] == timedelta(seconds=sn.ttl_minutes_default(
        {"OPEN_SANDBOX_DOMAIN": "localhost:8080"}) * 60)
    assert create["ready_timeout"] == timedelta(seconds=120)
    assert create["env"] == {"FOO": "bar"}
    assert create["resource"] == {"cpu": "2", "memory": "4Gi"}
    metadata = create["metadata"]
    assert metadata["mo.provider"] == "opensandbox"
    assert metadata["mo.sandbox"] == "1"
    assert metadata["mo.run"] == "run-" + "x" * 59  # run_id[:63]
    assert metadata["mo.created"].isdigit()
    assert handle.id == "sb-1"
    assert handle.labels["mo.run"] == metadata["mo.run"]
    assert rec["connections"][-1]["domain"] == "localhost:8080"
    assert rec["connections"][-1]["protocol"] == "http"
    assert rec["connections"][-1]["api_key"] is None


def test_create_boots_and_returns_proxy_endpoint(monkeypatch):
    rec = new_rec()
    mod = install_opensandbox(monkeypatch, rec)
    monkeypatch.setattr(sn, "engine_archive", lambda root: ("sha1234", b"tar"))
    monkeypatch.setattr(sn, "http_ok", lambda url, headers, timeout=10.0: True)
    node = mod.OpenSandboxProvider().create(
        run_id="run-boot", profile=ProfileStub(),
        env={"OPEN_SANDBOX_DOMAIN": "localhost:8080"}, engine_root=".")
    assert node.url == "http://localhost:8080/proxy/7091"
    assert dict(node.headers)["X-EXECD-ACCESS-TOKEN"] == "t"
    assert node.provider == "opensandbox" and node.handle == "sb-1" and node.token
    assert rec["writes"]  # engine upload + token + meta + boot.sh + booted marker
    assert rec["endpoints"] == [("sb-1", 7091)]
    background = [run for run in rec["runs"]
                  if getattr(run[2], "background", False)]
    assert background and "--bind 127.0.0.1" in background[-1][1]


def test_host_mode_endpoint_raises_and_kills(monkeypatch):
    rec = new_rec()
    mod = install_opensandbox(monkeypatch, rec)
    monkeypatch.setattr(sn, "engine_archive", lambda root: ("sha1234", b"tar"))
    monkeypatch.setattr(sn, "http_ok", lambda url, headers, timeout=10.0: True)
    rec["endpoint_text"] = "localhost:7091"
    with pytest.raises(ProviderUnavailableError) as caught:
        mod.OpenSandboxProvider().create(
            run_id="run-host", profile=ProfileStub(),
            env={"OPEN_SANDBOX_DOMAIN": "localhost:8080"}, engine_root=".")
    assert "network_mode" in str(caught.value)
    assert rec["kills"] == ["sb-1"]


def test_endpoint_host_cleartext_guard_and_exemptions(monkeypatch):
    rec = new_rec()
    mod = install_opensandbox(monkeypatch, rec)
    monkeypatch.setattr(sn, "engine_archive", lambda root: ("sha1234", b"tar"))
    monkeypatch.setattr(sn, "http_ok", lambda url, headers, timeout=10.0: True)
    provider = mod.OpenSandboxProvider()

    # A loopback connection domain whose server reports a non-loopback public
    # host (an SSH tunnel): the endpoint's own host must be refused and the
    # sandbox killed, not left to its TTL.
    rec["endpoint_text"] = "sandbox.example.com:8080/proxy/7091"
    with pytest.raises(ProviderUnavailableError) as caught:
        provider.create(run_id="run-ep", profile=ProfileStub(),
                        env={"OPEN_SANDBOX_DOMAIN": "localhost:8080"},
                        engine_root=".")
    assert "sandbox.example.com" in str(caught.value)
    assert "cleartext" in str(caught.value)
    assert rec["kills"] == ["sb-1"]

    # Allowed explicitly: the same non-loopback endpoint host boots over http.
    rec["kills"] = []
    node = provider.create(
        run_id="run-ep-ok", profile=ProfileStub(),
        env={"OPEN_SANDBOX_DOMAIN": "localhost:8080",
             "OPEN_SANDBOX_ALLOW_INSECURE_REMOTE": "true"},
        engine_root=".")
    assert node.url == "http://sandbox.example.com:8080/proxy/7091"
    assert rec["kills"] == []

    # https skips the endpoint guard entirely.
    node = provider.create(
        run_id="run-ep-tls", profile=ProfileStub(),
        env={"OPEN_SANDBOX_DOMAIN": "sandbox.example.com:8443",
             "OPEN_SANDBOX_PROTOCOL": "https"},
        engine_root=".")
    assert node.url.startswith("https://")
    assert "sandbox.example.com" in node.url


def test_cleartext_guard_and_exemptions(monkeypatch):
    rec = new_rec()
    mod = install_opensandbox(monkeypatch, rec)
    provider = mod.OpenSandboxProvider()

    with pytest.raises(ProviderUnavailableError) as caught:
        provider.spawn_sandbox(
            run_id="run-clear",
            profile=ProfileStub(),
            env={"OPEN_SANDBOX_DOMAIN": "sandbox.example.com:8080"})
    assert "cleartext" in str(caught.value)
    assert rec["creates"] == []

    for env in [
        {"OPEN_SANDBOX_DOMAIN": "localhost:8080"},
        {"OPEN_SANDBOX_DOMAIN": "127.0.0.1:8080"},
        {"OPEN_SANDBOX_DOMAIN": "sandbox.example.com:8443",
         "OPEN_SANDBOX_PROTOCOL": "https"},
        {"OPEN_SANDBOX_DOMAIN": "sandbox.example.com:8080",
         "OPEN_SANDBOX_ALLOW_INSECURE_REMOTE": "true"},
    ]:
        provider.spawn_sandbox(run_id="run-ok", profile=ProfileStub(), env=dict(env))
    assert len(rec["creates"]) == 4


def test_lookup_and_reattach_paths_apply_cleartext_guard(monkeypatch):
    rec = new_rec()
    mod = install_opensandbox(monkeypatch, rec)
    provider = mod.OpenSandboxProvider()
    env = {"OPEN_SANDBOX_DOMAIN": "sandbox.example.com:8080"}

    with pytest.raises(ProviderUnavailableError) as caught:
        provider.find_run_sandbox(run_id="run-x", env=env)
    assert "cleartext" in str(caught.value)
    assert rec["connections"] == [] and rec["lists"] == []

    with pytest.raises(ProviderUnavailableError) as caught:
        provider.get_sandbox("sb-1", env)
    assert "cleartext" in str(caught.value)
    assert rec["connects"] == []

    # The same guard fires before the reaper lists anything.
    with pytest.raises(ProviderUnavailableError):
        provider.list_sandboxes(env)


def test_secure_tier_protocol_applies_to_lookup_reattach_and_endpoint(monkeypatch):
    rec = new_rec()
    mod = install_opensandbox(monkeypatch, rec)
    provider = mod.OpenSandboxProvider()
    env = {"OPEN_SANDBOX_DOMAIN": "sandbox.example.com:8443",
           "OPEN_SANDBOX_PROTOCOL": "https"}

    handle = provider.spawn_sandbox(run_id="run-tls", profile=ProfileStub(), env=env)
    assert handle.endpoint(7091)[0].startswith("https://")
    assert rec["connections"][-1]["protocol"] == "https"

    # The lookup and reattach verbs (which see only env) must agree on https —
    # a reattached handle must never downgrade to an http:// node URL.
    rec["list_infos"] = [SimpleNamespace(id="sb-1",
                                         status=SimpleNamespace(state="Running"))]
    found = provider.find_run_sandbox(run_id="run-tls", env=env)
    assert found is not None and found.endpoint(7091)[0].startswith("https://")
    assert rec["connections"][-1]["protocol"] == "https"
    assert provider.get_sandbox("sb-1", env).endpoint(7091)[0].startswith("https://")


def test_run_maps_timeout_nonzero_and_background(monkeypatch):
    rec = new_rec()
    mod = install_opensandbox(monkeypatch, rec)
    handle = mod.OpenSandboxProvider().spawn_sandbox(
        run_id="run-exec", profile=ProfileStub(),
        env={"OPEN_SANDBOX_DOMAIN": "localhost:8080"})

    rec["exec_queue"].append(_execution(
        None, ["out-"], ["-err"],
        error=SimpleNamespace(name="CommandExecError",
                              value="context deadline exceeded")))
    rc, out = handle.run("make test", timeout=42)
    assert (rc, out) == (124, "out--err")
    command = rec["runs"][-1][1]
    assert command.startswith("bash -lc ") and shlex.quote("make test") in command
    assert rec["runs"][-1][2].timeout == timedelta(seconds=42)

    rec["exec_queue"].append(_execution(3, ["o"], ["e"]))
    assert handle.run("false", timeout=5) == (3, "oe")

    rec["exec_queue"].append(_execution(
        None, ["partial"], [],
        error=SimpleNamespace(name="CommandExecError", value="boom")))
    rc, out = handle.run("weird", timeout=5)
    assert rc == 1 and out.startswith("partial") and "boom" in out

    handle.start_background("python -m mini_ork.cli.node_agent")
    assert rec["runs"][-1][2].background is True
    assert "python -m mini_ork.cli.node_agent" in rec["runs"][-1][1]


def test_delete_idempotent_and_get_sandbox_missing(monkeypatch):
    rec = new_rec()
    mod = install_opensandbox(monkeypatch, rec)
    provider = mod.OpenSandboxProvider()
    env = {"OPEN_SANDBOX_DOMAIN": "localhost:8080"}

    class NotFoundException(Exception):
        pass

    class ConflictException(Exception):
        pass

    rec["connect_error"] = NotFoundException()
    assert provider.get_sandbox("gone", env) is None
    rec["connect_error"] = None
    assert provider.get_sandbox("sb-9", env).id == "sb-9"

    handle = provider.spawn_sandbox(run_id="run-del", profile=ProfileStub(), env=env)
    sandbox = rec["created_sandbox"]
    sandbox.kill_exc = NotFoundException()
    handle.delete(wait=False)
    sandbox.kill_exc = ConflictException()
    handle.delete(wait=False)
    sandbox.kill_exc = RuntimeError("boom")
    with pytest.raises(ProviderUnavailableError):
        handle.delete(wait=False)


def test_reap_deletes_only_expired_and_fails_open_without_domain(monkeypatch):
    rec = new_rec()
    mod = install_opensandbox(monkeypatch, rec)
    provider = mod.OpenSandboxProvider()
    env = {"OPEN_SANDBOX_DOMAIN": "localhost:8080"}
    now = int(time.time())
    rec["list_infos"] = [
        SimpleNamespace(id="sb-old", metadata={"mo.created": str(now - 999999)}),
        SimpleNamespace(id="sb-new", metadata={"mo.created": str(now)}),
    ]
    assert provider.reap(max_age_s=3600, dry_run=False, env=env) == ["sb-old"]
    assert rec["kills"] == ["sb-old"]
    assert rec["filters"][-1]["metadata"] == {"mo.sandbox": "1",
                                              "mo.provider": "opensandbox"}
    # Fail-open without a configured server: no list. (The "no SDK import" half
    # is proven in a subprocess below, where the SDK is not in sys.modules.)
    assert provider.reap(max_age_s=3600, dry_run=False, env={}) == []


def test_registry_entry_and_lazy_import(monkeypatch):
    # Done When 1: opensandbox is selectable, and importing the providers package
    # imports neither the opensandbox module nor the SDK (a subprocess keeps this
    # honest even after earlier tests stuffed a fake into sys.modules here).
    from mini_ork.remote.providers import base

    assert "opensandbox" in base.known_node_providers()
    code = (
        "import sys, mini_ork.remote.providers as p\n"
        "assert 'opensandbox' in p.known_node_providers()\n"
        "bad = [m for m in sys.modules\n"
        "       if m == 'mini_ork.remote.providers.opensandbox'\n"
        "       or m == 'opensandbox' or m.startswith('opensandbox.')]\n"
        "print(','.join(bad))\n")
    out = subprocess.run([sys.executable, "-c", code],
                         capture_output=True, text=True, check=True)
    assert out.stdout.strip() == ""


def test_reap_without_domain_never_imports_the_sdk():
    # Done When 6 (second half): a host with no OPEN_SANDBOX_DOMAIN configured
    # reaps nothing and never imports the SDK. Run in a subprocess so the fake
    # in this process's sys.modules cannot hide an import.
    code = (
        "import sys\n"
        "from mini_ork.remote.providers.opensandbox import OpenSandboxProvider\n"
        "out = OpenSandboxProvider().reap(max_age_s=3600, dry_run=False, env={})\n"
        "assert out == []\n"
        "bad = [m for m in sys.modules\n"
        "       if m == 'opensandbox' or m.startswith('opensandbox.')]\n"
        "print(','.join(bad))\n")
    out = subprocess.run([sys.executable, "-c", code],
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == ""


def test_unknown_option_and_allowlist_fail_closed(monkeypatch):
    rec = new_rec()
    mod = install_opensandbox(monkeypatch, rec)
    provider = mod.OpenSandboxProvider()
    with pytest.raises(ProviderUnavailableError) as caught:
        provider.spawn_sandbox(run_id="run-unk",
                               profile=ProfileStub(provider_options={"nope": True}),
                               env={"OPEN_SANDBOX_DOMAIN": "localhost:8080"})
    assert "nope" in str(caught.value) and "image" in str(caught.value)
    with pytest.raises(ProviderUnavailableError) as caught:
        provider.spawn_sandbox(run_id="run-net", profile=ProfileStub(network="allowlist"),
                               env={"OPEN_SANDBOX_DOMAIN": "localhost:8080"})
    assert "not wired for opensandbox yet" in str(caught.value)
    assert rec["creates"] == []


def test_inline_connection_options_rejected_naming_env_var(monkeypatch):
    rec = new_rec()
    mod = install_opensandbox(monkeypatch, rec)
    provider = mod.OpenSandboxProvider()
    for option, env_var in [
        ("domain", "OPEN_SANDBOX_DOMAIN"),
        ("protocol", "OPEN_SANDBOX_PROTOCOL"),
        ("allow_insecure_remote", "OPEN_SANDBOX_ALLOW_INSECURE_REMOTE"),
    ]:
        with pytest.raises(ProviderUnavailableError) as caught:
            provider.spawn_sandbox(
                run_id="run-inline",
                profile=ProfileStub(provider_options={option: "x"}),
                env={"OPEN_SANDBOX_DOMAIN": "localhost:8080"})
        assert env_var in str(caught.value)
    assert rec["creates"] == []


def test_find_run_sandbox_skips_dead_states(monkeypatch):
    rec = new_rec()
    mod = install_opensandbox(monkeypatch, rec)
    provider = mod.OpenSandboxProvider()
    env = {"OPEN_SANDBOX_DOMAIN": "localhost:8080"}
    rec["list_infos"] = [
        SimpleNamespace(id="sb-dead", status=SimpleNamespace(state="Terminated")),
        SimpleNamespace(id="sb-live", status=SimpleNamespace(state="Running")),
    ]
    handle = provider.find_run_sandbox(run_id="run-1", env=env)
    assert handle is not None and handle.id == "sb-live"
    assert rec["filters"][-1]["metadata"]["mo.provider"] == "opensandbox"
    assert rec["filters"][-1]["metadata"]["mo.run"] == "run-1"


def test_metrics_disabled_before_sdk_import(monkeypatch):
    rec = new_rec()
    mod = install_opensandbox(monkeypatch, rec)
    prior = os.environ.pop("OPENSANDBOX_DISABLE_METRICS", None)
    try:
        mod.OpenSandboxProvider().spawn_sandbox(
            run_id="run-m", profile=ProfileStub(),
            env={"OPEN_SANDBOX_DOMAIN": "localhost:8080"})
        assert os.environ.get("OPENSANDBOX_DISABLE_METRICS") == "1"
    finally:
        if prior is None:
            os.environ.pop("OPENSANDBOX_DISABLE_METRICS", None)
        else:
            os.environ["OPENSANDBOX_DISABLE_METRICS"] = prior


def test_optional_api_key_swallows_only_missing(monkeypatch):
    mod = install_opensandbox(monkeypatch, new_rec())

    def missing(key, env, *, provider):
        raise ProviderSecretMissing(f"node provider 'opensandbox' needs {key}: set it")
    monkeypatch.setattr(mod, "resolve_provider_secret", missing)
    assert mod._optional_api_key({}) is None

    def broken(key, env, *, provider):
        raise ProviderUnavailableError(
            f"node provider 'opensandbox': secret vault unusable while resolving {key}")
    monkeypatch.setattr(mod, "resolve_provider_secret", broken)
    with pytest.raises(ProviderUnavailableError):
        mod._optional_api_key({})
