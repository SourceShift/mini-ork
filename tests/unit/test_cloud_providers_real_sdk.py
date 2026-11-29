"""Real-SDK conformance for the boxd, Tenki and OpenSandbox node providers.

Drives each provider's full ``create()`` boot path AND every other
``NodeProvider`` verb (``find_run_sandbox``, ``get_sandbox``,
``list_sandboxes``, ``attach``, ``release``) against the REAL vendor SDK
objects: every attribute the adapter touches is resolved on the real object or
class (a wrong path raises ``AttributeError`` exactly as in production) and every
call is bound against the real signature (a wrong argument raises ``TypeError``).
Calls are then answered by a per-test canned responder instead of the network,
so no test touches the network and the SDK constructors are called with dummy
keys only (verified to do no I/O).

Each provider's case is skipped individually when its SDK is not importable
(``pytest.importorskip``), so CI — which does not install the optional SDKs —
collects this file and skips every case cleanly with a reason naming the missing
module, while a developer with ``boxd``/``tenki``/``opensandbox`` installed gets
the real check.
"""
from __future__ import annotations

import inspect
import typing
from types import SimpleNamespace as NS

import pytest


class _Spy:
    """Resolve attributes on the real object/class and bind calls to the real
    signature, then hand off to a canned responder instead of doing I/O.

    ``unbound`` marks a class (or an instance attribute that is a class, e.g.
    ``sandbox.fs``): its methods are unbound, so a placeholder ``self`` is
    prepended when binding. ``instance_values`` supplies attributes that only
    exist after ``__init__`` (Tenki's ``id``); ``instance_attrs`` supplies
    post-``__init__`` class-typed attributes (Tenki's ``fs``).
    """

    def __init__(self, target, path, responder, calls, *, unbound=False,
                 instance_attrs=None, instance_values=None):
        self._target = target
        self._path = path
        self._responder = responder
        self._calls = calls
        self._unbound = unbound
        self._iattrs = instance_attrs or {}
        self._ivals = instance_values or {}

    def __getattr__(self, name):
        if name in self._ivals:
            return self._ivals[name]
        if name in self._iattrs:
            return _Spy(self._iattrs[name], f"{self._path}.{name}",
                        self._responder, self._calls, unbound=True)
        if self._unbound and isinstance(
                inspect.getattr_static(self._target, name, None), property):
            # A property on the real class (Tenki's ``Sandbox.info``): an instance
            # returns its VALUE, so answer through the responder instead of
            # wrapping the descriptor. Calling it, as a method, then fails exactly
            # like the real SDK does.
            path = f"{self._path}.{name}"
            self._calls.append(path)
            return self._responder(path, (), {})
        val = getattr(self._target, name)  # AttributeError on a wrong path
        path = f"{self._path}.{name}"
        if callable(val) and not inspect.isclass(val):
            sig = inspect.signature(val)

            def call(*a, **kw):
                if self._unbound:
                    sig.bind(None, *a, **kw)  # unbound method: first param is self
                else:
                    sig.bind(*a, **kw)  # TypeError on a wrong signature
                self._calls.append(path)
                return self._responder(path, a, kw)

            return call
        return _Spy(val, path, self._responder, self._calls,
                    unbound=self._unbound)


def _check_ctor(cls, kwargs, label, calls):
    """The adapter's constructor kwargs must bind to the real signature."""
    inspect.signature(cls).bind(**kwargs)
    calls.append(f"{label}({', '.join(sorted(kwargs))})")


def _profile(provider):
    from mini_ork.remote.environments import Environment

    return Environment(name=provider, provider=provider, provider_options={},
                       setup="", env={}, network="full")


def _patch_boot(monkeypatch, sandbox_node):
    monkeypatch.setattr(sandbox_node, "engine_archive",
                        lambda root: ("0" * 40, b"tar"))
    monkeypatch.setattr(sandbox_node, "http_ok",
                        lambda url, headers, timeout=10.0: True)


def test_boxd_create_boots_against_the_real_sdk(monkeypatch, tmp_path):
    boxd = pytest.importorskip("boxd")
    from mini_ork.remote.providers import boxd as boxd_mod
    from mini_ork.remote.providers import sandbox_node

    _patch_boot(monkeypatch, sandbox_node)
    calls: list[str] = []
    machine: dict = {}

    def responder(path, a, kw):
        if path.endswith("machines.create"):
            machine.update(id="m-1", name=a[0] if a else kw.get("name"),
                           status="running", labels=kw.get("labels") or {})
            return NS(**machine)
        if path.endswith("wait_until_ready") or path.endswith("machines.get"):
            return NS(**machine)
        if path.endswith("machines.exec"):
            cmd = " ".join(a[1]) if isinstance(a[1], (list, tuple)) else str(a[1])
            out = "/home/boxd" if '"$HOME"' in cmd else ""
            return NS(exit_code=0, stdout=out, stderr="")
        if path.endswith("files.upload"):
            return len(a[2])
        if path.endswith("files.download"):
            return b""
        if path.endswith("proxies.create"):
            return NS(name=a[1], port=a[2])
        if path.endswith("proxies.list"):
            return [NS(name="agent",
                       domain=f"agent.{machine['name']}.boxd.sh", port=7091)]
        if path.endswith("machines.list"):
            return []
        return None

    def fake_boxd(**kw):
        _check_ctor(boxd.Boxd, kw, "boxd.Boxd", calls)
        # The real constructor does no I/O, so a dummy key is safe.
        return _Spy(boxd.Boxd(api_key="bxd_test"), "client", responder, calls)

    monkeypatch.setattr(boxd_mod, "_sdk", lambda: NS(
        Boxd=fake_boxd,
        **{k: getattr(boxd, k) for k in dir(boxd) if k.endswith("Error")}))
    # The adapter caches its client per (key hash, base_url, region); start clean.
    monkeypatch.setattr(boxd_mod, "_clients", {})

    node = boxd_mod.BoxdProvider().create(
        run_id="conformance-boxd",
        profile=_profile("boxd"),
        env={"BOXD_API_KEY": "bxd_test"},
        engine_root=str(tmp_path))

    assert type(node).__name__ == "NodeEndpoint"
    assert node.url.startswith("https://agent.")
    assert "client.machines.files.upload" in calls
    assert "client.machines.proxies.create" in calls


def test_tenki_create_boots_against_the_real_sdk(monkeypatch, tmp_path):
    tenki_sandbox = pytest.importorskip("tenki_sandbox")
    from tenki_sandbox import fs as real_fs
    from mini_ork.remote.providers import sandbox_node
    from mini_ork.remote.providers import tenki as tenki_mod

    _patch_boot(monkeypatch, sandbox_node)
    calls: list[str] = []
    fs_cls = real_fs.SandboxFS  # what Sandbox.__init__ assigns to self.fs
    sandbox_cls = tenki_sandbox.Sandbox
    state: dict = {}

    def sandbox_spy(meta):
        return _Spy(sandbox_cls, "sandbox", responder, calls, unbound=True,
                    instance_attrs={"fs": fs_cls},
                    instance_values={"id": "sb-1"})

    def responder(path, a, kw):
        if path.endswith("Client.create"):
            state["meta"] = kw.get("metadata") or {}
            return sandbox_spy(state["meta"])
        if path.endswith("Client.get"):
            return sandbox_spy(state.get("meta", {}))
        if path.endswith("Client.list"):
            return []
        if path.endswith("sandbox.info"):
            return NS(metadata=state.get("meta", {}), state="RUNNING",
                      id="sb-1", tags=())
        if path.endswith("sandbox.exec"):
            joined = " ".join(str(x) for x in a)
            out = b"/home/tenki" if '"$HOME"' in joined else b""
            return NS(exit_code=0, stdout=out, stderr=b"", timed_out=False)
        if path.endswith("expose_port"):
            return NS(url="https://t1.sb.tenki.sh", port=a[0])
        if path.endswith("fs.read_bytes"):
            return b""
        return None

    def fake_client(**kw):
        _check_ctor(tenki_sandbox.Client, kw, "tenki_sandbox.Client", calls)
        return _Spy(tenki_sandbox.Client, "Client", responder, calls, unbound=True)

    monkeypatch.setattr(tenki_mod, "_sdk", lambda: NS(
        Client=fake_client,
        **{k: getattr(tenki_sandbox, k)
           for k in dir(tenki_sandbox) if k.endswith("Error")}))
    if hasattr(tenki_mod, "_clients"):
        monkeypatch.setattr(tenki_mod, "_clients", {})

    node = tenki_mod.TenkiProvider().create(
        run_id="conformance-tenki",
        profile=_profile("tenki"),
        env={"LUXOR_API_KEY": "lx_test"},
        engine_root=str(tmp_path))

    assert type(node).__name__ == "NodeEndpoint"
    assert node.url.startswith("https://")
    assert "sandbox.fs.write_bytes" in calls
    assert "sandbox.expose_port" in calls


def test_opensandbox_create_boots_against_the_real_sdk(monkeypatch, tmp_path):
    pytest.importorskip("opensandbox")
    from opensandbox.config.connection_sync import ConnectionConfigSync
    from opensandbox.models.execd import RunCommandOpts
    from opensandbox.models.sandboxes import SandboxFilter
    from opensandbox.sync.manager import SandboxManagerSync
    from opensandbox.sync.sandbox import SandboxSync
    from mini_ork.remote.providers import opensandbox as os_mod
    from mini_ork.remote.providers import sandbox_node

    _patch_boot(monkeypatch, sandbox_node)
    calls: list[str] = []
    state: dict = {}

    # ``SandboxSync.files`` / ``.commands`` are properties, so resolving them on
    # the class yields a ``property`` object, not the service class. Read the
    # real service classes from the getters' return annotations instead.
    files_cls = typing.get_type_hints(
        inspect.getattr_static(SandboxSync, "files").fget)["return"]
    commands_cls = typing.get_type_hints(
        inspect.getattr_static(SandboxSync, "commands").fget)["return"]

    def sandbox_spy(meta):
        return _Spy(SandboxSync, "sandbox", responder, calls, unbound=True,
                    instance_attrs={"files": files_cls, "commands": commands_cls},
                    instance_values={"id": "sb-1"})

    def responder(path, a, kw):
        if path.endswith("sandbox.commands.run"):
            out = "/root" if '"$HOME"' in a[0] else ""
            return NS(exit_code=0, logs=NS(stdout=[NS(text=out)] if out else [],
                                          stderr=[]), error=None)
        if path.endswith("sandbox.files.write_file"):
            return None
        if path.endswith("sandbox.files.read_bytes"):
            return b""
        if path.endswith("sandbox.get_endpoint"):
            return NS(endpoint="localhost:8080/proxy/7091",
                      headers={"X-EXECD-ACCESS-TOKEN": "t"})
        if path.endswith("sandbox.get_info"):
            return NS(status=NS(state="Running"), metadata=state.get("meta", {}))
        return None

    class FakeSandboxSync:
        @classmethod
        def create(cls, **kwargs):
            inspect.signature(SandboxSync.create).bind(**kwargs)
            calls.append(f"SandboxSync.create({', '.join(sorted(kwargs))})")
            state["meta"] = kwargs.get("metadata") or {}
            return sandbox_spy(state["meta"])

        @classmethod
        def connect(cls, sandbox_id=None, **kwargs):
            inspect.signature(SandboxSync.connect).bind(sandbox_id, **kwargs)
            calls.append(f"SandboxSync.connect({sandbox_id!r})")
            return sandbox_spy(state.get("meta", {}))

    class _Manager:
        def list_sandbox_infos(self, *args, **kwargs):
            calls.append("SandboxManagerSync.list_sandbox_infos")
            return NS(sandbox_infos=[])

    class FakeSandboxManagerSync:
        @classmethod
        def create(cls, *args, **kwargs):
            inspect.signature(SandboxManagerSync.create).bind(*args, **kwargs)
            calls.append("SandboxManagerSync.create")
            return _Manager()

    # The pydantic models are real so their field names are checked for real;
    # only the classmethods that would hit the network are faked.
    monkeypatch.setattr(os_mod, "_sdk", lambda: NS(
        SandboxSync=FakeSandboxSync,
        SandboxManagerSync=FakeSandboxManagerSync,
        ConnectionConfigSync=ConnectionConfigSync,
        RunCommandOpts=RunCommandOpts,
        SandboxFilter=SandboxFilter,
    ))

    node = os_mod.OpenSandboxProvider().create(
        run_id="conformance-opensandbox",
        profile=_profile("opensandbox"),
        env={"OPEN_SANDBOX_DOMAIN": "localhost:8080"},
        engine_root=str(tmp_path))

    assert type(node).__name__ == "NodeEndpoint"
    assert node.url == "http://localhost:8080/proxy/7091"
    assert dict(node.headers)["X-EXECD-ACCESS-TOKEN"] == "t"
    # create() runs find_run_sandbox first (SandboxManagerSync.create + list),
    # so SandboxSync.create is not the first recorded call — only that it ran.
    assert calls[0] == "SandboxManagerSync.create"
    assert any(c == "SandboxSync.create" or c.startswith("SandboxSync.create(")
               for c in calls)
    assert any("files.write_file" in c for c in calls)
    assert any("commands.run" in c for c in calls)
    assert "sandbox.get_endpoint" in calls


def test_boxd_every_verb_against_the_real_sdk(monkeypatch):
    boxd = pytest.importorskip("boxd")
    from mini_ork.remote.providers import boxd as boxd_mod
    from mini_ork.remote.providers import sandbox_node

    _patch_boot(monkeypatch, sandbox_node)
    calls: list[str] = []
    machine = {"id": "m-boxd-1", "name": "mo-conformance-boxd",
               "status": "running",
               "labels": {"mo-provider": "boxd", "mo-run": "conformance-boxd"}}

    def responder(path, a, kw):
        if path.endswith("machines.get"):
            return NS(**machine)
        if path.endswith("machines.exec"):
            cmd = " ".join(a[1]) if isinstance(a[1], (list, tuple)) else str(a[1])
            out = "/home/boxd" if '"$HOME"' in cmd else ""
            return NS(exit_code=0, stdout=out, stderr="")
        if path.endswith("files.download"):
            path_arg = a[1] if len(a) > 1 else kw.get("path")
            if str(path_arg).endswith("node-token"):
                return b"spec-token"
            if str(path_arg).endswith("node.json"):
                return (b'{"python": "python3", "sha": "'
                        + b"0" * 40
                        + b'", "state": "/state", "port": 7091, '
                          b'"bind": "0.0.0.0"}')
            return b"1"
        if path.endswith("proxies.create"):
            return NS(name=a[1], port=a[2])
        if path.endswith("proxies.list"):
            return [NS(name="agent",
                       domain=f"agent.{machine['name']}.boxd.sh", port=7091)]
        if path.endswith("machines.list"):
            return [NS(**machine)]
        return None

    def fake_boxd(**kw):
        _check_ctor(boxd.Boxd, kw, "boxd.Boxd", calls)
        return _Spy(boxd.Boxd(api_key="bxd_test"), "client", responder, calls)

    monkeypatch.setattr(boxd_mod, "_sdk", lambda: NS(
        Boxd=fake_boxd,
        **{k: getattr(boxd, k) for k in dir(boxd) if k.endswith("Error")}))
    # The adapter caches its client per (key hash, base_url, region, org); start
    # clean so the env below does not inherit a client from another case.
    monkeypatch.setattr(boxd_mod, "_clients", {})

    provider = boxd_mod.BoxdProvider()
    env = {"BOXD_API_KEY": "bxd_test", "BOXD_REGION": "nyc",
           "BOXD_ORG": "acme", "BOXD_BASE_URL": "https://boxd.example"}

    found = provider.find_run_sandbox(run_id="conformance-boxd", env=env)
    assert found is not None
    got = provider.get_sandbox("m-boxd-1", env)
    assert got is not None
    listed = list(provider.list_sandboxes(env))
    assert listed
    node = provider.attach("m-boxd-1", env=env)
    assert type(node).__name__ == "NodeEndpoint"
    provider.release("m-boxd-1", env=env)

    assert "client.machines.get" in calls
    assert "client.machines.list" in calls
    assert "client.machines.delete" in calls


def test_tenki_every_verb_against_the_real_sdk(monkeypatch):
    tenki_sandbox = pytest.importorskip("tenki_sandbox")
    from tenki_sandbox import fs as real_fs
    from mini_ork.remote.providers import sandbox_node
    from mini_ork.remote.providers import tenki as tenki_mod

    _patch_boot(monkeypatch, sandbox_node)
    calls: list[str] = []
    fs_cls = real_fs.SandboxFS  # what Sandbox.__init__ assigns to self.fs
    sandbox_cls = tenki_sandbox.Sandbox
    state: dict = {"meta": {"mo.run": "conformance-tenki"}}

    def sandbox_spy(meta):
        return _Spy(sandbox_cls, "sandbox", responder, calls, unbound=True,
                    instance_attrs={"fs": fs_cls},
                    instance_values={"id": "sb-1"})

    def responder(path, a, kw):
        if path.endswith("Client.create"):
            state["meta"] = kw.get("metadata") or {}
            return sandbox_spy(state["meta"])
        if path.endswith("Client.get"):
            return sandbox_spy(state.get("meta", {}))
        if path.endswith("Client.list"):
            return [sandbox_spy(state.get("meta", {}))]
        if path.endswith("sandbox.info"):
            return NS(metadata=state.get("meta", {}), state="RUNNING",
                      id="sb-1", tags=())
        if path.endswith("sandbox.exec"):
            joined = " ".join(str(x) for x in a)
            out = b"/home/tenki" if '"$HOME"' in joined else b""
            return NS(exit_code=0, stdout=out, stderr=b"", timed_out=False)
        if path.endswith("sandbox.close"):
            return None
        if path.endswith("expose_port"):
            return NS(url="https://t1.sb.tenki.sh", port=a[0])
        if path.endswith("fs.read_bytes"):
            path_arg = a[0]
            if str(path_arg).endswith("node-token"):
                return b"spec-token"
            if str(path_arg).endswith("node.json"):
                return (b'{"python": "python3", "sha": "'
                        + b"0" * 40
                        + b'", "state": "/state", "port": 7091, '
                          b'"bind": "0.0.0.0"}')
            return b"1"
        return None

    def fake_client(**kw):
        _check_ctor(tenki_sandbox.Client, kw, "tenki_sandbox.Client", calls)
        return _Spy(tenki_sandbox.Client, "Client", responder, calls, unbound=True)

    monkeypatch.setattr(tenki_mod, "_sdk", lambda: NS(
        Client=fake_client,
        **{k: getattr(tenki_sandbox, k)
           for k in dir(tenki_sandbox) if k.endswith("Error")}))
    if hasattr(tenki_mod, "_clients"):
        monkeypatch.setattr(tenki_mod, "_clients", {})

    provider = tenki_mod.TenkiProvider()
    env = {"LUXOR_API_KEY": "lx_test", "LUXOR_WORKSPACE_ID": "ws_1",
           "LUXOR_BASE_URL": "https://api.example"}

    found = provider.find_run_sandbox(run_id="conformance-tenki", env=env)
    assert found is not None
    got = provider.get_sandbox("sb-1", env)
    assert got is not None
    listed = list(provider.list_sandboxes(env))
    assert listed
    node = provider.attach("sb-1", env=env)
    assert type(node).__name__ == "NodeEndpoint"
    provider.release("sb-1", env=env)

    assert "Client.get" in calls
    assert "Client.list" in calls
    assert "sandbox.close" in calls


def test_opensandbox_every_verb_against_the_real_sdk(monkeypatch):
    pytest.importorskip("opensandbox")
    from opensandbox.config.connection_sync import ConnectionConfigSync
    from opensandbox.models.execd import RunCommandOpts
    from opensandbox.models.sandboxes import SandboxFilter
    from opensandbox.sync.manager import SandboxManagerSync
    from opensandbox.sync.sandbox import SandboxSync
    from mini_ork.remote.providers import opensandbox as os_mod
    from mini_ork.remote.providers import sandbox_node

    _patch_boot(monkeypatch, sandbox_node)
    calls: list[str] = []
    state: dict = {"meta": {"mo.run": "conformance-opensandbox"}}

    files_cls = typing.get_type_hints(
        inspect.getattr_static(SandboxSync, "files").fget)["return"]
    commands_cls = typing.get_type_hints(
        inspect.getattr_static(SandboxSync, "commands").fget)["return"]

    def sandbox_spy(meta):
        return _Spy(SandboxSync, "sandbox", responder, calls, unbound=True,
                    instance_attrs={"files": files_cls, "commands": commands_cls},
                    instance_values={"id": "sb-1"})

    def responder(path, a, kw):
        if path.endswith("sandbox.commands.run"):
            out = "/root" if '"$HOME"' in a[0] else ""
            return NS(exit_code=0, logs=NS(stdout=[NS(text=out)] if out else [],
                                          stderr=[]), error=None)
        if path.endswith("sandbox.files.write_file"):
            return None
        if path.endswith("sandbox.files.read_bytes"):
            path_arg = a[0]
            if str(path_arg).endswith("node-token"):
                return b"spec-token"
            if str(path_arg).endswith("node.json"):
                return (b'{"python": "python3", "sha": "'
                        + b"0" * 40
                        + b'", "state": "/state", "port": 7091, '
                          b'"bind": "127.0.0.1"}')
            return b"1"
        if path.endswith("sandbox.get_endpoint"):
            return NS(endpoint="localhost:8080/proxy/7091",
                      headers={"X-EXECD-ACCESS-TOKEN": "t"})
        if path.endswith("sandbox.get_info"):
            return NS(status=NS(state="Running"), metadata=state.get("meta", {}))
        if path.endswith("sandbox.kill"):
            return None
        return None

    class FakeSandboxSync:
        @classmethod
        def create(cls, **kwargs):
            inspect.signature(SandboxSync.create).bind(**kwargs)
            calls.append(f"SandboxSync.create({', '.join(sorted(kwargs))})")
            state["meta"] = kwargs.get("metadata") or {}
            return sandbox_spy(state["meta"])

        @classmethod
        def connect(cls, sandbox_id=None, **kwargs):
            inspect.signature(SandboxSync.connect).bind(sandbox_id, **kwargs)
            calls.append(f"SandboxSync.connect({sandbox_id!r})")
            return sandbox_spy(state.get("meta", {}))

    class _Manager:
        def list_sandbox_infos(self, *args, **kwargs):
            calls.append("SandboxManagerSync.list_sandbox_infos")
            return NS(sandbox_infos=[NS(
                id="sb-1", status=NS(state="Running"),
                metadata=state.get("meta", {}))])

    class FakeSandboxManagerSync:
        @classmethod
        def create(cls, *args, **kwargs):
            inspect.signature(SandboxManagerSync.create).bind(*args, **kwargs)
            calls.append("SandboxManagerSync.create")
            return _Manager()

    monkeypatch.setattr(os_mod, "_sdk", lambda: NS(
        SandboxSync=FakeSandboxSync,
        SandboxManagerSync=FakeSandboxManagerSync,
        ConnectionConfigSync=ConnectionConfigSync,
        RunCommandOpts=RunCommandOpts,
        SandboxFilter=SandboxFilter,
    ))

    provider = os_mod.OpenSandboxProvider()
    env = {"OPEN_SANDBOX_DOMAIN": "localhost:8080"}

    found = provider.find_run_sandbox(run_id="conformance-opensandbox", env=env)
    assert found is not None
    got = provider.get_sandbox("sb-1", env)
    assert got is not None
    listed = list(provider.list_sandboxes(env))
    assert listed
    node = provider.attach("sb-1", env=env)
    assert type(node).__name__ == "NodeEndpoint"
    provider.release("sb-1", env=env)

    assert any(c.startswith("SandboxSync.connect(") for c in calls)
    assert "SandboxManagerSync.list_sandbox_infos" in calls
    assert "sandbox.kill" in calls
