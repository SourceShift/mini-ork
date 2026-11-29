"""Done-When 2–4: the ``node_bind`` / ``--edge-tls`` seam in the shared
sandbox-node boot sequence, plus the ``_LAZY_PROVIDERS`` wiring.

The loopback start-command literal is pinned against today's string on purpose:
the contract demands it stay byte-identical, so do not "fix" this literal.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import mini_ork
from mini_ork.remote.providers import base as providers_base
from mini_ork.remote.providers.base import ProviderUnavailableError
from mini_ork.remote.providers import sandbox_node as sn
from mini_ork.remote.providers.sandbox_node import BootOptions, SandboxNodeProvider

REPO = Path(mini_ork.__file__).resolve().parents[1]

BASE = "/home/u/.mini-ork-node"
META = {"python": "python3", "sha": "deadbeef", "state": BASE + "/state",
        "port": 7091}
PINNED_LOOPBACK_START = (
    'cd /home/u/.mini-ork-node && MO_NODE_TOKEN="$(cat /home/u/.mini-ork-node/node-token)" '
    'PYTHONPATH=/home/u/.mini-ork-node/state/engines/deadbeef '
    '"$(cat /home/u/.mini-ork-node/node-python 2>/dev/null || echo python3)" '
    '-m mini_ork.cli.node_agent --runtime host --state-dir /home/u/.mini-ork-node/state '
    '--bind 127.0.0.1 --port 7091 >> /home/u/.mini-ork-node/node-agent.log 2>&1'
)


class _RecHandle:
    """A SandboxHandle that only records what the boot sequence does to it."""

    def __init__(self, url):
        self.id, self.name, self.labels = "sb-1", "probe", {}
        self._url = url
        self.uploads = []
        self.bgs = []
        self.deletes = []

    def alive(self):
        return True

    def home(self):
        return "/home/probe"

    def run(self, command, *, timeout):
        return (0, "")

    def upload(self, data, path):
        self.uploads.append((path, bytes(data)))

    def download(self, path):
        return b"1"

    def start_background(self, command):
        self.bgs.append(command)

    def endpoint(self, port):
        return (self._url, {})

    def delete(self, *, wait):
        self.deletes.append(wait)


class _ProbeProvider(SandboxNodeProvider):
    name = "edgeprobe"

    def __init__(self, url, node_bind=None):
        self._url = url
        if node_bind is not None:
            self.node_bind = node_bind
        self.spawned = None

    def boot_options(self, profile, env):
        return BootOptions(python="python3", bootstrap=False, setup="")

    def spawn_sandbox(self, *, run_id, profile, env, node_id=""):
        self.spawned = _RecHandle(self._url)
        return self.spawned

    def find_run_sandbox(self, *, run_id, env, node_id=""):
        return None

    def get_sandbox(self, handle, env):
        return None

    def list_sandboxes(self, env):
        return []


def _fake_boot_seam(monkeypatch):
    monkeypatch.setattr(sn, "engine_archive", lambda root: ("sha-abcd", b"tarball"))
    monkeypatch.setattr(sn, "http_ok", lambda url, headers, timeout=10.0: True)


@pytest.mark.parametrize("bind", ["127.0.0.1", "::1", "localhost"])
def test_loopback_start_command_is_byte_identical(bind):
    with_bind = sn.start_command(base=BASE, meta={**META, "bind": bind})
    assert with_bind == PINNED_LOOPBACK_START


def test_missing_bind_meta_start_command_is_byte_identical():
    assert sn.start_command(base=BASE, meta=dict(META)) == PINNED_LOOPBACK_START


def test_edge_bind_start_command_renders_edge_tls():
    cmd = sn.start_command(base=BASE, meta={**META, "bind": "0.0.0.0"})
    assert "--bind 0.0.0.0 --edge-tls" in cmd
    assert "--bind 127.0.0.1" not in cmd
    assert cmd.replace("--bind 0.0.0.0 --edge-tls", "--bind 127.0.0.1") \
        == PINNED_LOOPBACK_START


def test_provider_node_bind_defaults_to_loopback():
    assert SandboxNodeProvider.node_bind == "127.0.0.1"


def test_nonloopback_provider_refuses_cleartext_endpoint_and_deletes(monkeypatch):
    _fake_boot_seam(monkeypatch)
    provider = _ProbeProvider("http://edge.example:7091", node_bind="0.0.0.0")
    with pytest.raises(ProviderUnavailableError) as excinfo:
        provider.create(run_id="r1", profile=None, env={}, engine_root=".")
    message = str(excinfo.value)
    assert "https" in message and "0.0.0.0" in message and "edgeprobe" in message
    assert provider.spawned.deletes == [False]


def test_nonloopback_provider_boots_over_https(monkeypatch):
    _fake_boot_seam(monkeypatch)
    provider = _ProbeProvider("https://edge.example", node_bind="0.0.0.0")
    node = provider.create(run_id="r2", profile=None, env={}, engine_root=".")
    assert node.url == "https://edge.example"
    assert node.provider == "edgeprobe"
    meta_uploaded = json.loads(next(
        data for path, data in provider.spawned.uploads if path.endswith("/node.json")))
    assert meta_uploaded.get("bind") == "0.0.0.0"
    assert len(provider.spawned.bgs) == 1
    assert "--bind 0.0.0.0 --edge-tls" in provider.spawned.bgs[0]


def test_loopback_provider_accepts_http_endpoint_unchanged(monkeypatch):
    _fake_boot_seam(monkeypatch)
    provider = _ProbeProvider("http://127.0.0.1:4020")
    node = provider.create(run_id="r3", profile=None, env={}, engine_root=".")
    assert node.url == "http://127.0.0.1:4020"
    meta_uploaded = json.loads(next(
        data for path, data in provider.spawned.uploads if path.endswith("/node.json")))
    assert meta_uploaded.get("bind") == "127.0.0.1"
    assert "--edge-tls" not in provider.spawned.bgs[0]
    assert "--bind 127.0.0.1" in provider.spawned.bgs[0]


def test_lazy_providers_registered_and_package_import_stays_lazy():
    assert providers_base._LAZY_PROVIDERS.get("boxd") == "mini_ork.remote.providers.boxd"
    assert providers_base._LAZY_PROVIDERS.get("tenki") == "mini_ork.remote.providers.tenki"
    assert {"boxd", "tenki"} <= set(providers_base.known_node_providers())
    code = (
        "import sys\n"
        "import mini_ork.remote.providers\n"
        "leaked = [m for m in sys.modules if m in "
        "('boxd', 'tenki_sandbox', 'mini_ork.remote.providers.boxd',\n"
        "                     'mini_ork.remote.providers.tenki')]\n"
        "assert not leaked, leaked\n"
        "from mini_ork.remote.providers.base import known_node_providers\n"
        "names = known_node_providers()\n"
        "assert 'boxd' in names and 'tenki' in names, names\n"
        "print('LAZY-OK')\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO) + os.pathsep + env.get("PYTHONPATH", "")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True,
                            text=True, cwd=str(REPO), env=env, timeout=300)
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
    assert "LAZY-OK" in result.stdout
