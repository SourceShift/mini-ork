"""boxd node provider against a fake ``boxd`` SDK (no network, no key).

The fake is installed with ``monkeypatch.setitem(sys.modules, "boxd", …)``.
The live counterpart is ``scripts/smoke_sandbox_node.py --provider boxd`` (not
yet run); these pin the adapter's own decisions.
"""
from __future__ import annotations

import importlib
import re
import sys
import time
import types

import pytest

from mini_ork.remote.providers import sandbox_node as sn
from mini_ork.remote.providers.base import ProviderUnavailableError
from mini_ork.remote.providers.sandbox_node import node_label


# --- the fake `boxd` SDK --------------------------------------------------------


class BoxdError(Exception):
    pass


class NotFoundError(BoxdError):
    pass


class ConflictError(BoxdError):
    pass


class ExecResult:
    def __init__(self, stdout=b"", stderr=b"", exit_code=0):
        self.stdout, self.stderr, self.exit_code = stdout, stderr, exit_code


class Proxy:
    def __init__(self, name, domain):
        self.name, self.domain = name, domain


class Machine:
    def __init__(self, mid, name, status="running", labels=None):
        self.id, self.name, self.status = mid, name, status
        self.labels = dict(labels or {})
        self.created_at = "2026-11-29T00:00:00Z"


def new_rec():
    return {"machines": [], "creates": [], "order": [], "wait_ready": [],
            "lists": [], "list_orgs": [], "deletes": [],
            "execs": [], "egress": [], "clients": [], "proxy_creates": [],
            "file_uploads": [], "file_downloads": []}


def make_boxd_fake(rec):
    module = types.ModuleType("boxd")
    module.BoxdError = BoxdError
    module.NotFoundError = NotFoundError
    module.ConflictError = ConflictError

    class Machines:
        def __init__(self):
            self.files = Files()
            self.proxies = Proxies()

        def create(self, name, *, image=None, from_snapshot=None, org=None,
                   env=None, isolated=False, labels=None, vcpu=None,
                   memory=None, disk=None, delete_after=None, region=None):
            machine = Machine(f"m{len(rec['machines']) + 1}", name, "running",
                              dict(labels or {}))
            rec["machines"].append(machine)
            rec["creates"].append({"name": name, "machine": machine, "kwargs": {
                "image": image, "from_snapshot": from_snapshot, "org": org,
                "env": env, "isolated": isolated, "labels": dict(labels or {}),
                "vcpu": vcpu, "disk": disk, "delete_after": delete_after,
                "region": region}})
            rec["order"].append("create")
            return machine

        def wait_until_ready(self, machine_id, timeout=None):
            rec["order"].append("wait_until_ready")
            rec["wait_ready"].append((machine_id, timeout))
            if rec.get("wait_ready_raises") is not None:
                raise rec["wait_ready_raises"]

        def list(self, labels=None, org=None, region=None):
            rec["lists"].append(dict(labels or {}))
            rec["list_orgs"].append(org)
            source = rec["list_result"] if "list_result" in rec else rec["machines"]
            return list(source)

        def get(self, machine_id, *, region=None):
            for machine in rec["machines"]:
                if machine.id == machine_id or machine.name == machine_id:
                    return machine
            raise NotFoundError(f"machine {machine_id} not found")

        def delete(self, machine_id):
            if not any(m.id == machine_id for m in rec["machines"]):
                raise NotFoundError(machine_id)
            rec["machines"] = [m for m in rec["machines"] if m.id != machine_id]
            rec["deletes"].append(machine_id)

        def exec(self, machine_id, command, *, env=None, cwd=None, timeout=None):
            rec["execs"].append({"id": machine_id, "command": command,
                                 "timeout": timeout})
            if 'printf %s "$HOME"' in _cmd_text(command):
                return ExecResult(stdout=b"/home/boxd", stderr=b"", exit_code=0)
            if rec.get("exec_raises") is not None:
                raise rec["exec_raises"]
            if rec.get("exec_result") is not None:
                return rec["exec_result"]
            return ExecResult(stdout=b"", stderr=b"", exit_code=0)

        def set_egress_allow(self, machine_id, entries):
            rec["order"].append("set_egress_allow")
            rec["egress"].append((machine_id, list(entries or [])))

    class Files:
        def upload(self, machine_id, path, data):
            rec["file_uploads"].append((machine_id, path, bytes(data)))

        def download(self, machine_id, path):
            rec["file_downloads"].append((machine_id, path))
            return rec.get("file_store", {}).get(path, b"")

    class Proxies:
        def create(self, name, proxy_name, port):
            rec["proxy_creates"].append((name, proxy_name, port))
            prior = [p for p in rec["proxy_creates"][:-1]
                     if p[0] == name and p[1] == proxy_name]
            if prior:
                raise ConflictError(f"proxy {name}/{proxy_name} exists")

        def list(self, name):
            if "proxy_list_override" in rec:
                return list(rec["proxy_list_override"])
            return [Proxy(pn, f"{name}-{pn}.boxd.sh")
                    for (n, pn, _port) in rec["proxy_creates"] if n == name]

    class Boxd:
        def __init__(self, *, api_key=None, token=None, base_url=None,
                     region=None):
            rec["clients"].append({"api_key": api_key, "token": token,
                                   "base_url": base_url, "region": region})
            self.machines = Machines()

    module.Boxd = Boxd
    return module


def _cmd_text(command):
    if isinstance(command, (list, tuple)):
        return " ".join(str(part) for part in command)
    return str(command)


class ProfileStub:
    def __init__(self, provider="boxd", provider_options=None, image=None,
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


def boxd_mod():
    return importlib.import_module("mini_ork.remote.providers.boxd")


def install_boxd(monkeypatch, rec):
    monkeypatch.setitem(sys.modules, "boxd", make_boxd_fake(rec))


def seal_vault(monkeypatch):
    import mini_ork.dispatch.vault as vault

    class _EmptyVault:
        def resolve(self, key):
            return ""

    monkeypatch.setattr(vault, "vault_environment", lambda env=None: _EmptyVault())


# --- the probes -----------------------------------------------------------------


def test_create_boots_machine_and_proxies_endpoint(monkeypatch):
    rec = new_rec()
    install_boxd(monkeypatch, rec)
    provider = boxd_mod().BoxdProvider()
    monkeypatch.setattr(sn, "engine_archive", lambda root: ("sha1234", b"tar"))
    monkeypatch.setattr(sn, "http_ok", lambda url, headers, timeout=10.0: True)
    node = provider.create(run_id="run-happy",
                           profile=ProfileStub(image="ubuntu-24.04-img",
                                               env={"FOO": "bar"}),
                           env={"BOXD_API_KEY": "bxd-happy-1"}, engine_root=".")
    kwargs = rec["creates"][0]["kwargs"]
    machine = rec["creates"][0]["machine"]
    assert rec["clients"][0]["api_key"] == "bxd-happy-1"
    assert kwargs["isolated"] is True
    assert kwargs["delete_after"] == 21600
    assert kwargs["env"] == {"FOO": "bar"}
    assert kwargs["image"] == "ubuntu-24.04-img"
    assert "memory" not in kwargs
    labels = kwargs["labels"]
    assert labels["mo-sandbox"] == "1" and labels["mo-provider"] == "boxd"
    assert labels["mo-run"] == "run-happy" and labels["mo-created"].isdigit()
    assert "mo-node" not in labels
    assert all("." not in k for k in labels)
    assert rec["order"][:2] == ["create", "wait_until_ready"]
    assert rec["wait_ready"][0][0] == machine.id
    assert float(rec["wait_ready"][0][1]) == 180.0
    assert rec["egress"] == []
    assert (machine.name, "agent", 7091) in rec["proxy_creates"]
    assert node.url == f"https://{machine.name}-agent.boxd.sh"
    assert node.headers == {} and node.provider == "boxd"
    assert node.handle == machine.id
    assert any("--bind 0.0.0.0 --edge-tls" in _cmd_text(e["command"])
               for e in rec["execs"])


def test_spawn_name_shape_truncation_and_uniqueness(monkeypatch):
    rec = new_rec()
    install_boxd(monkeypatch, rec)
    provider = boxd_mod().BoxdProvider()
    env = {"BOXD_API_KEY": "bxd-names"}
    long_run = "run-" + "x" * 80
    provider.spawn_sandbox(run_id=long_run, profile=ProfileStub(), env=env,
                           node_id="researcher:12")
    provider.spawn_sandbox(run_id=long_run, profile=ProfileStub(), env=env,
                           node_id="researcher:12")
    provider.spawn_sandbox(run_id=long_run, profile=ProfileStub(), env=env)
    names = [c["name"] for c in rec["creates"]]
    assert len(names) == 3
    for name in names:
        assert re.fullmatch(r"mo-.*-[0-9a-f]{6}", name)
        assert len(name) <= 63
    assert names[0] != names[1]


def test_one_client_reused_per_process(monkeypatch):
    rec = new_rec()
    install_boxd(monkeypatch, rec)
    provider = boxd_mod().BoxdProvider()
    env = {"BOXD_API_KEY": "bxd-cache-key"}
    provider.spawn_sandbox(run_id="run-a", profile=ProfileStub(), env=env)
    provider.spawn_sandbox(run_id="run-b", profile=ProfileStub(), env=env)
    assert len(rec["clients"]) == 1


def test_base_url_and_region_env_fallback_reach_lookups(monkeypatch):
    rec = new_rec()
    install_boxd(monkeypatch, rec)
    provider = boxd_mod().BoxdProvider()
    env = {"BOXD_API_KEY": "bxd-url",
           "BOXD_BASE_URL": "https://api.example.com", "BOXD_REGION": "nyc"}
    provider.list_sandboxes(env)
    provider.find_run_sandbox(run_id="run-x", env=env)
    provider.get_sandbox("m1", env=env)
    assert rec["clients"] and all(c["base_url"] == "https://api.example.com"
                                  and c["region"] == "nyc" for c in rec["clients"])


def test_invalid_region_env_fails_closed_before_any_client(monkeypatch):
    rec = new_rec()
    install_boxd(monkeypatch, rec)
    provider = boxd_mod().BoxdProvider()
    env = {"BOXD_API_KEY": "bxd-ams", "BOXD_REGION": "ams"}
    with pytest.raises(ProviderUnavailableError) as excinfo:
        provider.spawn_sandbox(run_id="run-ams", profile=ProfileStub(), env=env)
    assert "BOXD_REGION" in str(excinfo.value)
    assert rec["clients"] == [] and rec["creates"] == []


def test_org_env_reaches_create_and_list_and_get_succeeds(monkeypatch):
    rec = new_rec()
    install_boxd(monkeypatch, rec)
    provider = boxd_mod().BoxdProvider()
    env = {"BOXD_API_KEY": "bxd-org", "BOXD_ORG": "acme"}
    handle = provider.spawn_sandbox(run_id="run-org", profile=ProfileStub(), env=env)
    assert rec["creates"][0]["kwargs"]["org"] == "acme"
    provider.find_run_sandbox(run_id="run-org", env=env)
    provider.list_sandboxes(env)
    assert rec["list_orgs"] == ["acme", "acme"]
    # get_sandbox no longer threads org into the SDK's get (the real signature
    # has no org keyword); with BOXD_ORG set it must simply succeed.
    assert provider.get_sandbox(handle.id, env=env) is not None


def test_get_sandbox_with_org_env_succeeds(monkeypatch):
    rec = new_rec()
    install_boxd(monkeypatch, rec)
    provider = boxd_mod().BoxdProvider()
    env = {"BOXD_API_KEY": "bxd-org-get", "BOXD_ORG": "acme"}
    handle = provider.spawn_sandbox(run_id="run-org-get", profile=ProfileStub(), env=env)
    assert provider.get_sandbox(handle.id, env=env) is not None


def test_sdk_missing_names_the_pip_extra(monkeypatch):
    monkeypatch.setitem(sys.modules, "boxd", None)
    provider = boxd_mod().BoxdProvider()
    with pytest.raises(ProviderUnavailableError) as excinfo:
        provider.spawn_sandbox(run_id="run-nosdk", profile=ProfileStub(),
                               env={"BOXD_API_KEY": "bxd-nosdk"})
    assert "mini-ork[boxd]" in str(excinfo.value)


def test_run_wraps_in_coreutils_timeout_and_combines_output(monkeypatch):
    rec = new_rec()
    install_boxd(monkeypatch, rec)
    provider = boxd_mod().BoxdProvider()
    handle = provider.spawn_sandbox(run_id="run-exec", profile=ProfileStub(),
                                    env={"BOXD_API_KEY": "bxd-exec"})
    rec["exec_result"] = ExecResult(stdout=b"out\xff", stderr=b"err", exit_code=3)
    rc, out = handle.run("echo hi", timeout=17)
    execs = [e for e in rec["execs"] if "echo hi" in _cmd_text(e["command"])]
    assert len(execs) == 1
    assert execs[0]["command"] == ["bash", "-lc", "timeout -k 5 17 bash -lc 'echo hi'"]
    assert execs[0]["timeout"] == 47
    assert rc == 3 and out == "out�err"


def test_exec_timeout_maps_to_124_other_sdk_errors_unavailable(monkeypatch):
    rec = new_rec()
    install_boxd(monkeypatch, rec)
    provider = boxd_mod().BoxdProvider()
    handle = provider.spawn_sandbox(run_id="run-t", profile=ProfileStub(),
                                    env={"BOXD_API_KEY": "bxd-t"})
    rec["exec_raises"] = BoxdError("exec timed out")
    rc, out = handle.run("sleep 999", timeout=5)
    assert rc == 124 and "timeout" in out.lower()
    rec["exec_raises"] = BoxdError("disk on fire")
    with pytest.raises(ProviderUnavailableError):
        handle.run("x", timeout=5)


def test_missing_key_fails_closed_before_any_sdk_call(monkeypatch):
    rec = new_rec()
    install_boxd(monkeypatch, rec)
    seal_vault(monkeypatch)
    provider = boxd_mod().BoxdProvider()
    with pytest.raises(ProviderUnavailableError) as excinfo:
        provider.spawn_sandbox(run_id="run-nokey", profile=ProfileStub(), env={})
    assert "BOXD_API_KEY" in str(excinfo.value)
    assert rec["clients"] == [] and rec["creates"] == []


def test_notfound_on_get_and_delete_means_gone(monkeypatch):
    rec = new_rec()
    install_boxd(monkeypatch, rec)
    provider = boxd_mod().BoxdProvider()
    env = {"BOXD_API_KEY": "bxd-gone"}
    handle = provider.spawn_sandbox(run_id="run-gone", profile=ProfileStub(), env=env)
    assert provider.get_sandbox("no-such-machine", env=env) is None
    handle.delete(wait=True)
    handle.delete(wait=True)
    assert rec["deletes"] == [handle.id]
    assert provider.get_sandbox(handle.id, env=env) is None


def test_reap_deletes_only_expired_machines(monkeypatch):
    rec = new_rec()
    install_boxd(monkeypatch, rec)
    provider = boxd_mod().BoxdProvider()
    now = int(time.time())
    old = Machine("m-old", "mo-old-1", "running",
                  {"mo-sandbox": "1", "mo-provider": "boxd",
                   "mo-created": str(now - 999999)})
    fresh = Machine("m-new", "mo-new-1", "running",
                    {"mo-sandbox": "1", "mo-provider": "boxd", "mo-created": str(now)})
    rec["list_result"] = [old, fresh]
    rec["machines"] = [old, fresh]
    reaped = provider.reap(max_age_s=3600, dry_run=False,
                           env={"BOXD_API_KEY": "bxd-reap"})
    assert reaped == ["m-old"] and rec["deletes"] == ["m-old"]
    assert rec["lists"] == [{"mo-sandbox": "1", "mo-provider": "boxd"}]


@pytest.mark.parametrize("stub_kwargs,needles", [
    ({"provider_options": {"bogus": 1}}, ["image", "ttl_s"]),
    ({"provider_options": {"region": "tokyo"}}, ["BOXD_REGION"]),
    ({"provider_options": {"org": "acme"}}, ["BOXD_ORG"]),
    ({"provider_options": {"base_url": "https://x"}}, ["BOXD_BASE_URL"]),
    ({"resources": {"cpus": 3}}, ["1", "2", "4", "8"]),
    ({"resources": {"cpus": 2, "memory": "16g"}}, None),
    ({"network": "allowlist", "allow_domains": []}, ["allow_domains"]),
])
def test_option_and_resource_errors_fail_closed(monkeypatch, stub_kwargs, needles):
    rec = new_rec()
    install_boxd(monkeypatch, rec)
    provider = boxd_mod().BoxdProvider()
    with pytest.raises(ProviderUnavailableError) as excinfo:
        provider.spawn_sandbox(run_id="run-bad", profile=ProfileStub(**stub_kwargs),
                               env={"BOXD_API_KEY": "bxd-err"})
    for needle in needles or []:
        assert needle in str(excinfo.value)
    assert rec["creates"] == []


def test_allowlist_calls_set_egress_allow_after_ready(monkeypatch):
    rec = new_rec()
    install_boxd(monkeypatch, rec)
    provider = boxd_mod().BoxdProvider()
    profile = ProfileStub(network="allowlist",
                          allow_domains=["pypi.org", "*.example.com"])
    provider.spawn_sandbox(run_id="run-eg", profile=profile,
                           env={"BOXD_API_KEY": "bxd-egress"})
    machine = rec["creates"][0]["machine"]
    assert rec["egress"] == [(machine.id, ["pypi.org", "*.example.com"])]
    assert rec["order"] == ["create", "wait_until_ready", "set_egress_allow"]


def test_failure_after_create_deletes_the_machine(monkeypatch):
    rec = new_rec()
    install_boxd(monkeypatch, rec)
    rec["wait_ready_raises"] = RuntimeError("never ready")
    provider = boxd_mod().BoxdProvider()
    with pytest.raises(ProviderUnavailableError):
        provider.spawn_sandbox(run_id="run-fail", profile=ProfileStub(),
                               env={"BOXD_API_KEY": "bxd-fail"})
    assert len(rec["creates"]) == 1
    assert rec["deletes"] == [rec["creates"][0]["machine"].id]


def test_label_mapping_round_trip(monkeypatch):
    module = boxd_mod()
    dotted = {"mo.sandbox": "1", "mo.provider": "boxd", "mo.run": "run-x",
              "mo.created": "123", "mo.node": "impl_0"}
    hyphenated = module._to_boxd(dict(dotted))
    assert hyphenated == {"mo-sandbox": "1", "mo-provider": "boxd",
                          "mo-run": "run-x", "mo-created": "123", "mo-node": "impl_0"}
    assert module._from_boxd(dict(hyphenated)) == dotted
    rec = new_rec()
    install_boxd(monkeypatch, rec)
    provider = module.BoxdProvider()
    env = {"BOXD_API_KEY": "bxd-labels"}
    spawned = provider.spawn_sandbox(run_id="run-lab", profile=ProfileStub(),
                                     env=env, node_id="implementer:0")
    fetched = provider.get_sandbox(spawned.id, env=env)
    assert fetched.labels["mo.provider"] == "boxd"
    assert fetched.labels["mo.run"] == "run-lab"
    assert fetched.labels["mo.node"] == node_label("implementer:0")


def test_find_run_sandbox_skips_dead_machines(monkeypatch):
    rec = new_rec()
    install_boxd(monkeypatch, rec)
    provider = boxd_mod().BoxdProvider()
    env = {"BOXD_API_KEY": "bxd-find"}
    now = str(int(time.time()))
    live = Machine("m-live", "mo-live", "Running",
                   {"mo-provider": "boxd", "mo-run": "run-find", "mo-created": now})
    deleted = Machine("m-del", "mo-del", "deleted",
                      {"mo-provider": "boxd", "mo-run": "run-find", "mo-created": now})
    failed = Machine("m-fail", "mo-fail", "failed",
                     {"mo-provider": "boxd", "mo-run": "run-find", "mo-created": now})
    rec["list_result"] = [deleted, failed, live]
    found = provider.find_run_sandbox(run_id="run-find", env=env)
    assert found is not None and found.id == "m-live"
    assert found.alive() is True
    assert rec["lists"][0] == {"mo-provider": "boxd", "mo-run": "run-find"}
    provider.find_run_sandbox(run_id="run-find", env=env, node_id="implementer:0")
    assert rec["lists"][-1] == {"mo-provider": "boxd", "mo-run": "run-find",
                                "mo-node": node_label("implementer:0")}
    rec["list_result"] = [deleted, failed]
    assert provider.find_run_sandbox(run_id="run-find", env=env) is None


def test_fake_client_mirrors_the_real_shape_no_top_level_files_or_proxies():
    rec = new_rec()
    client = make_boxd_fake(rec).Boxd(api_key="bxd-shape")
    with pytest.raises(AttributeError):
        client.files
    with pytest.raises(AttributeError):
        client.proxies
    assert client.machines.files is not None
    assert client.machines.proxies is not None


def test_handle_home_files_and_proxy_conflict(monkeypatch):
    rec = new_rec()
    install_boxd(monkeypatch, rec)
    provider = boxd_mod().BoxdProvider()
    env = {"BOXD_API_KEY": "bxd-handle"}
    handle = provider.spawn_sandbox(run_id="run-h", profile=ProfileStub(), env=env)
    assert handle.home() == "/home/boxd" == handle.home()
    printfs = [e for e in rec["execs"] if 'printf %s "$HOME"' in _cmd_text(e["command"])]
    assert len(printfs) == 1
    handle.upload(b"payload", "/home/boxd/x.bin")
    assert rec["file_uploads"] == [(handle.id, "/home/boxd/x.bin", b"payload")]
    rec["file_store"] = {"/home/boxd/x.bin": b"payload"}
    assert handle.download("/home/boxd/x.bin") == b"payload"
    url_first, headers_first = handle.endpoint(7091)
    url_again, headers_again = handle.endpoint(7091)
    assert url_first == f"https://{rec['creates'][0]['machine'].name}-agent.boxd.sh"
    assert url_first == url_again and headers_first == {} and headers_again == {}
    assert len(rec["proxy_creates"]) == 2
    rec["proxy_list_override"] = []
    with pytest.raises(ProviderUnavailableError):
        handle.endpoint(7091)
