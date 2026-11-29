"""veFaaS node provider against a fake ``_http`` seam (no network, no key).

The boot sequence itself is shared with Daytona and covered by
``test_daytona_provider.py``; these pin the adapter's own decisions: the
BytePlus SigV4 signer, the env-only connection resolution, the AIO data plane,
and the TTL reap. The live counterpart is
``scripts/smoke_sandbox_node.py --provider vefaas``, which has not been run yet
(the provider is experimental)."""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import shlex
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime, timezone

import pytest

from mini_ork.remote.providers import base
from mini_ork.remote.providers import sandbox_node as sn
from mini_ork.remote.providers import vefaas as vf

AK = "AKTEST"
SK = "SKTEST"
GW = "gw-token"
BASE = "https://aio.example.test"


class StubProfile:
    def __init__(self, provider_options=None, resources=None, network="", env=None):
        self.provider_options = dict(provider_options or {})
        self.resources = dict(resources) if resources is not None else None
        self.network = network
        self.env = dict(env or {})
        self.setup = ""
        self.setup_timeout_s = 900.0


def make_env(**over):
    env = {
        "BYTEPLUS_ACCESS_KEY_ID": AK,
        "BYTEPLUS_SECRET_ACCESS_KEY": SK,
        "BYTEPLUS_VEFAAS_SANDBOX_APP_ID": "fn-1",
        "BYTEPLUS_VEFAAS_SANDBOX_BASE_URL": BASE,
    }
    for key, value in over.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


class FakeHTTP:
    """The single network seam, faked: control plane by ``Action=``, else AIO."""

    def __init__(self):
        self.calls = []
        self.sandboxes = {}
        self.create_id = "sbx-created-1"
        self.create_statuses = None
        self._poll_count = 0
        self.kill_error_code = None
        self.describe_error_code = None
        self.error_status = None       # HTTP status for _error responses (default 200)
        self.error_raw = None          # when set, _error returns this raw body
        self.exec_overrides = {}
        self.exec_raw = None           # when set, exec returns this raw 200 body
        self.default_exec = {"exit_code": 0, "stdout": "", "stderr": "",
                             "status": "completed"}
        self.ignore_list_filter = False  # ListSandboxes returns everything
        self.ignore_page_number = False  # ListSandboxes always returns page 1
        self.omit_total = False          # ListSandboxes omits Result.Total

    def __call__(self, method, url, *, headers, body, timeout):
        self.calls.append({"method": method, "url": url, "headers": dict(headers),
                           "body": body, "timeout": timeout})
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        action = (query.get("Action") or [""])[0]
        if action:
            return self._control(action, self._payload(self.calls[-1]))
        return self._data(method, url, body)

    @staticmethod
    def _payload(call):
        body = call.get("body")
        return json.loads(body.decode("utf-8")) if body else {}

    def _envelope(self, result):
        return 200, json.dumps({"ResponseMetadata": {"RequestId": "req"},
                                "Result": result}).encode("utf-8")

    def _error(self, code):
        if self.error_raw is not None:
            return self.error_status or 200, self.error_raw
        body = json.dumps({"ResponseMetadata": {"RequestId": "req",
                                                "Error": {"Code": code}}}).encode("utf-8")
        return self.error_status or 200, body

    def control_calls(self, action=None):
        out = []
        for call in self.calls:
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(call["url"]).query)
            name = (query.get("Action") or [""])[0]
            if name and (action is None or name == action):
                out.append((name, call))
        return out

    def actions(self):
        return [name for name, _ in self.control_calls()]

    def data_calls(self, path=None):
        out = []
        for call in self.calls:
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(call["url"]).query)
            if not (query.get("Action") or [""])[0]:
                if path is None or urllib.parse.urlsplit(call["url"]).path == path:
                    out.append(call)
        return out

    def _control(self, action, payload):
        if action == "CreateSandbox":
            self._poll_count = 0
            self.sandboxes[self.create_id] = {"Status": "Running",
                                              "Metadata": dict(payload.get("Metadata") or {})}
            return self._envelope({"SandboxId": self.create_id})
        if action == "DescribeSandbox":
            if self.describe_error_code:
                return self._error(self.describe_error_code)
            sid = str(payload.get("SandboxId") or "")
            spec = self.sandboxes.get(sid)
            if spec is None:
                return self._error("SandboxNotFound")
            status = spec["Status"]
            if sid == self.create_id and self.create_statuses is not None:
                status = self.create_statuses[min(self._poll_count,
                                                  len(self.create_statuses) - 1)]
                self._poll_count += 1
            return self._envelope({"SandboxId": sid, "Id": sid, "Status": status,
                                   "Metadata": spec["Metadata"]})
        if action == "ListSandboxes":
            flt = dict(payload.get("Metadata") or {})
            if self.ignore_list_filter:
                matched = list(self.sandboxes)
            else:
                matched = [sid for sid, spec in self.sandboxes.items()
                           if flt.items() <= spec["Metadata"].items()]
            number = 1 if self.ignore_page_number else int(payload.get("PageNumber") or 1)
            size = int(payload.get("PageSize") or 100)
            page = matched[(number - 1) * size: number * size]
            result = {"Sandboxes": [{"SandboxId": sid,
                                     "Status": self.sandboxes[sid]["Status"],
                                     "Metadata": self.sandboxes[sid]["Metadata"]}
                                    for sid in page]}
            if not self.omit_total:
                result["Total"] = len(matched)
            return self._envelope(result)
        if action == "KillSandbox":
            if self.kill_error_code:
                return self._error(self.kill_error_code)
            self.sandboxes.pop(str(payload.get("SandboxId") or ""), None)
            return self._envelope({})
        return self._error("UnsupportedAction")

    def _data(self, method, url, body):
        path = urllib.parse.urlsplit(url).path
        if path == "/v1/bash/exec":
            if self.exec_raw is not None:
                return 200, self.exec_raw
            command = str(self._payload({"body": body}).get("command") or "")
            response = dict(self.default_exec)
            for marker, override in self.exec_overrides.items():
                if marker in command:
                    response.update(override)
            if "printf" in command and "$HOME" in command:
                response.update({"exit_code": 0, "stdout": "/home/gem\n", "stderr": "",
                                 "status": "completed"})
            return 200, json.dumps(response).encode("utf-8")
        if path == "/v1/file/upload":
            return 200, b""
        if path == "/v1/file/download":
            return 200, b"download-bytes"
        return 404, b"{}"


@pytest.fixture
def fake(monkeypatch):
    f = FakeHTTP()
    monkeypatch.setattr(vf, "_http", f)
    return f


@pytest.fixture
def quiet_boot(monkeypatch):
    monkeypatch.setattr(sn, "engine_archive", lambda root: ("s" * 40, b"archive-bytes"))
    monkeypatch.setattr(sn, "http_ok", lambda url, headers, timeout=10.0: True)


def _create(run_id="run-1", profile=None, env=None):
    return vf.VeFaaSProvider().create(run_id=run_id, profile=profile or StubProfile(),
                                      env=env or make_env(), engine_root="/engine")


# --- Done When 1: the signer -----------------------------------------------------


def _expected_authorization(host, x_date, body, session_token=None):
    body_hash = hashlib.sha256(body).hexdigest()
    signed = {"content-type": "application/json; charset=utf-8", "host": host,
              "x-content-sha256": body_hash, "x-date": x_date}
    if session_token:
        signed["x-security-token"] = session_token
    names = sorted(signed)
    canonical_headers = "".join(f"{n}:{signed[n]}\n" for n in names)
    canonical_query = "Action=ListSandboxes&Version=2024-06-06"
    canonical_request = "\n".join(["POST", "/", canonical_query, canonical_headers,
                                   ";".join(names), body_hash])
    scope = f"{x_date[:8]}/ap-southeast-1/vefaas/request"
    string_to_sign = "\n".join(["HMAC-SHA256", x_date, scope,
                                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()])
    key = hmac.new(SK.encode("utf-8"), x_date[:8].encode("utf-8"), hashlib.sha256).digest()
    for step in ("ap-southeast-1", "vefaas", "request"):
        key = hmac.new(key, step.encode("utf-8"), hashlib.sha256).digest()
    signature = hmac.new(key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    return (f"HMAC-SHA256 Credential={AK}/{scope}, SignedHeaders={';'.join(names)}, "
            f"Signature={signature}")


def test_sign_v4_headers_reproduces_the_fixed_vector():
    x_date = "20260102T030405Z"
    body = b"{}"
    headers = {"Host": "vefaas.ap-southeast-1.byteplusapi.com", "X-Date": x_date,
               "X-Content-Sha256": hashlib.sha256(body).hexdigest(),
               "Content-Type": "application/json; charset=utf-8"}
    auth = vf.sign_v4_headers(access_key=AK, secret_key=SK, region="ap-southeast-1",
                              method="POST", path="/",
                              query={"Action": "ListSandboxes", "Version": "2024-06-06"},
                              headers=headers, body=body)
    assert auth == _expected_authorization("vefaas.ap-southeast-1.byteplusapi.com",
                                           x_date, body)


def test_sign_v4_headers_strips_default_port_from_host():
    x_date = "20260102T030405Z"
    body = b"{}"
    base = {"X-Date": x_date, "X-Content-Sha256": hashlib.sha256(body).hexdigest(),
            "Content-Type": "application/json; charset=utf-8"}
    auth = vf.sign_v4_headers(access_key=AK, secret_key=SK, region="ap-southeast-1",
                              method="POST", path="/",
                              query={"Action": "ListSandboxes", "Version": "2024-06-06"},
                              headers={**base, "Host": "example.com:443"}, body=body)
    assert auth == _expected_authorization("example.com", x_date, body)


# The pinned OFFICIAL vector, computed with BytePlus/Volcengine's own
# ``volcenginesdkcore.signv4.SignerV4`` on 2026-11-29. It is a literal: never
# re-computed, so any one-byte change to the canonical request fails this test.

PINNED_AUTHORIZATION = (
    "HMAC-SHA256 Credential=AK-SAMPLE/20261120/ap-southeast-1/vefaas/request, "
    "SignedHeaders=content-type;host;x-content-sha256;x-date;x-security-token, "
    "Signature=b9adaf80457faa7a5bf04f0317f78f0ed3a8683daf4395502d838db4984637f6"
)

_PINNED_VECTOR_TIME = datetime(2026, 11, 20, 10, 30, 45, tzinfo=timezone.utc)


class _FrozenDatetime(datetime):
    """A stand-in for ``vf.datetime``: ``now()`` pinned at the vector time."""

    @classmethod
    def now(cls, tz=None):
        return _PINNED_VECTOR_TIME if tz is not None else _PINNED_VECTOR_TIME.replace(tzinfo=None)


def test_request_pins_the_official_signer_vector(monkeypatch):
    captured = {}

    def fake_http(method, url, *, headers, body, timeout):
        captured.update(method=method, url=url, headers=dict(headers), body=body)
        return 200, b'{"ResponseMetadata": {}, "Result": {"SandboxId": "sbx-vec-1"}}'

    monkeypatch.setattr(vf, "_http", fake_http)
    monkeypatch.setattr(vf, "datetime", _FrozenDatetime)

    client = vf._VeFaaSClient(
        access_key="AK-SAMPLE", secret_key="SK-SAMPLE-SECRET",
        session_token="STS-TOKEN-123", region="ap-southeast-1",
        endpoint="https://vefaas.ap-southeast-1.byteplusapi.com", timeout=30)
    result = client._request("CreateSandbox", {"FunctionId": "fn-123", "Timeout": 60})

    assert result.get("SandboxId") == "sbx-vec-1"
    assert captured["method"] == "POST"
    assert captured["body"] == b'{"FunctionId": "fn-123", "Timeout": 60}'
    assert captured["headers"]["X-Date"] == "20261120T103045Z"
    assert captured["headers"]["Authorization"] == PINNED_AUTHORIZATION


# --- Done When 2: wiring ----------------------------------------------------------


def test_known_node_providers_includes_vefaas_and_import_is_lazy():
    assert "vefaas" in base.known_node_providers()
    code = ("import sys\n"
            "import mini_ork.remote.providers\n"
            "assert 'mini_ork.remote.providers.vefaas' not in sys.modules\n"
            "print('lazy-ok')\n")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         check=True)
    assert out.stdout.strip() == "lazy-ok"


def test_provider_class_surface():
    provider = vf.VeFaaSProvider()
    assert vf.NAME == "vefaas"
    assert isinstance(provider, sn.SandboxNodeProvider)
    assert provider.name == "vefaas"
    assert provider.sdk_module == ""
    assert tuple(provider.credential_keys) == ("BYTEPLUS_ACCESS_KEY_ID",
                                               "BYTEPLUS_SECRET_ACCESS_KEY")
    assert provider.node_bind == "127.0.0.1"
    assert "experimental" in provider.kind.lower()
    assert "deer-flow" in (vf.__doc__ or "") + (vf.sign_v4_headers.__doc__ or "")
    assert "MIT" in (vf.__doc__ or "") + (vf.sign_v4_headers.__doc__ or "")


# --- Done When 3: create ---------------------------------------------------------


def test_create_boots_node_agent_behind_the_instance_header(fake, quiet_boot):
    env = make_env()
    profile = StubProfile(env={"MO_SPEC_ENV": "1"}, resources={"cpus": 2, "memory": "4g"})
    node = _create(run_id="run-1", profile=profile, env=env)
    assert node.url == f"{BASE}/proxy/7091"
    assert node.headers.get("X-Faas-Instance-Name") == "sbx-created-1"
    assert node.handle == "sbx-created-1"
    assert node.provider == "vefaas" and node.setup_applied is True
    actions = fake.actions()
    assert actions.index("ListSandboxes") < actions.index("CreateSandbox")
    assert actions.index("CreateSandbox") < actions.index("DescribeSandbox")
    created = FakeHTTP._payload(fake.control_calls("CreateSandbox")[0][1])
    assert created["FunctionId"] == "fn-1"
    assert created["Timeout"] == sn.ttl_minutes_default(env)
    assert created["TimeoutUnit"] == "minute"
    assert created["CpuMilli"] == 2000
    assert created["MemoryMB"] == 4096
    assert {"Key": "MO_SPEC_ENV", "Value": "1"} in (created.get("Envs") or [])
    labels = created["Metadata"]
    assert labels["mo.provider"] == "vefaas" and labels["mo.run"] == "run-1"
    assert labels["mo.sandbox"] == "1" and str(labels["mo.created"]).isdigit()
    execs = [FakeHTTP._payload(c) for c in fake.data_calls("/v1/bash/exec")]
    assert any("boot.sh" in p["command"] for p in execs)
    assert any("nohup" in p["command"] and "node_agent" in p["command"] for p in execs)
    uploads = fake.data_calls("/v1/file/upload")
    assert any(b"python3.11" in (c["body"] or b"") for c in uploads)


def test_spawn_polls_until_running(fake):
    fake.create_statuses = ["Pending", "Running"]
    handle = vf.VeFaaSProvider().spawn_sandbox(run_id="run-2", profile=StubProfile(),
                                               env=make_env(), node_id="")
    assert handle.id == "sbx-created-1"
    assert len(fake.control_calls("DescribeSandbox")) >= 2


def test_spawn_ready_timeout_kills_and_raises(fake):
    fake.create_statuses = ["Pending"]
    profile = StubProfile(provider_options={"ready_timeout_s": 0.3})
    with pytest.raises(base.ProviderUnavailableError):
        vf.VeFaaSProvider().spawn_sandbox(run_id="run-3", profile=profile, env=make_env())
    actions = fake.actions()
    assert "KillSandbox" in actions
    assert actions.index("CreateSandbox") < actions.index("KillSandbox")


# --- Done When 4: not-found semantics --------------------------------------------


def test_get_sandbox_not_found_returns_none_and_labels(fake):
    provider = vf.VeFaaSProvider()
    assert provider.get_sandbox("sbx-gone", make_env()) is None
    fake.sandboxes["sbx-live"] = {"Status": "Running",
                                  "Metadata": {"mo.provider": "vefaas", "mo.run": "r"}}
    handle = provider.get_sandbox("sbx-live", make_env())
    assert handle is not None and handle.id == "sbx-live"
    assert dict(handle.labels) == {"mo.provider": "vefaas", "mo.run": "r"}


def test_kill_not_found_is_success_other_codes_name_no_secret(fake):
    provider = vf.VeFaaSProvider()
    fake.sandboxes["sbx-live"] = {"Status": "Running", "Metadata": {}}
    handle = provider.get_sandbox("sbx-live", make_env())
    fake.kill_error_code = "SandboxNotFound"
    handle.delete(wait=True)
    fake.kill_error_code = "PermissionDenied"
    with pytest.raises(base.ProviderUnavailableError) as excinfo:
        handle.delete(wait=True)
    message = str(excinfo.value)
    assert "PermissionDenied" in message
    assert AK not in message and SK not in message


# --- Done When 5: the gateway access header --------------------------------------


def test_access_header_authorization_collides_before_any_http(fake):
    provider = vf.VeFaaSProvider()
    for header in ("Authorization", "authorization"):
        env = make_env(BYTEPLUS_VEFAAS_ACCESS_HEADER=header,
                       BYTEPLUS_VEFAAS_SANDBOX_ACCESS_TOKEN=GW)
        with pytest.raises(base.ProviderUnavailableError) as excinfo:
            provider.create(run_id="run-c", profile=StubProfile(), env=env,
                            engine_root="/engine")
        assert "Authorization" in str(excinfo.value)
    assert fake.calls == []


def test_gateway_token_in_custom_header_everywhere(fake, quiet_boot):
    env = make_env(BYTEPLUS_VEFAAS_ACCESS_HEADER="X-Api-Key",
                   BYTEPLUS_VEFAAS_SANDBOX_ACCESS_TOKEN=GW)
    node = _create(run_id="run-g", env=env)
    assert node.headers.get("X-Api-Key") == GW
    data = fake.data_calls()
    assert data
    for call in data:
        assert call["headers"].get("X-Api-Key") == GW
        assert call["headers"].get("X-Faas-Instance-Name") == "sbx-created-1"
    for call in fake.calls:
        assert GW not in call["url"]
        assert GW.encode("utf-8") not in (call["body"] or b"")


# --- Done When 6a/6: connection resolution ---------------------------------------


def test_region_env_routes_control_plane(fake, quiet_boot):
    env = make_env(BYTEPLUS_REGION="cn-beijing", BYTEPLUS_VEFAAS_SANDBOX_APP_ID="fn-1")
    provider = vf.VeFaaSProvider()
    node = provider.create(run_id="run-r", profile=StubProfile(), env=env,
                           engine_root="/engine")
    list(provider.list_sandboxes(env))
    provider.release(node.handle, env=env)
    control = fake.control_calls()
    assert control
    for _, call in control:
        assert call["url"].startswith("https://vefaas.cn-beijing.byteplusapi.com/")
        assert FakeHTTP._payload(call).get("FunctionId") == "fn-1"
    assert {"ListSandboxes", "CreateSandbox", "DescribeSandbox", "KillSandbox"} <= set(
        fake.actions())
    for call in fake.data_calls():
        assert call["url"].startswith(BASE)


@pytest.mark.parametrize("key,variable", [
    ("function_id", "BYTEPLUS_VEFAAS_SANDBOX_APP_ID"),
    ("sandbox_base_url", "BYTEPLUS_VEFAAS_SANDBOX_BASE_URL"),
    ("region", "BYTEPLUS_REGION"),
    ("endpoint", "BYTEPLUS_VEFAAS_ENDPOINT"),
    ("access_header", "BYTEPLUS_VEFAAS_ACCESS_HEADER"),
])
def test_connection_settings_in_provider_options_rejected(fake, key, variable):
    profile = StubProfile(provider_options={key: "inline"})
    with pytest.raises(base.ProviderUnavailableError) as excinfo:
        _create(profile=profile)
    assert variable in str(excinfo.value)
    assert fake.calls == []


@pytest.mark.parametrize("override", [
    {"BYTEPLUS_VEFAAS_SANDBOX_BASE_URL": "http://aio.example.test"},
    {"BYTEPLUS_VEFAAS_SANDBOX_BASE_URL": "https://user:pass@aio.example.test"},
    {"BYTEPLUS_VEFAAS_ENDPOINT": "http://vefaas.ap-southeast-1.byteplusapi.com"},
    {"BYTEPLUS_VEFAAS_ENDPOINT": "https://user:secret@vefaas.ap-southeast-1.byteplusapi.com"},
    {"BYTEPLUS_VEFAAS_SANDBOX_APP_ID": None},
    {"BYTEPLUS_ACCESS_KEY_ID": None},
    {"BYTEPLUS_SECRET_ACCESS_KEY": None},
])
def test_missing_or_insecure_settings_fail_closed(fake, tmp_path, override):
    env = make_env(MINI_ORK_HOME=str(tmp_path / "home"), **override)
    with pytest.raises(base.ProviderUnavailableError):
        _create(env=env)
    assert fake.calls == []


def test_allowlist_and_unknown_option_fail_closed(fake):
    provider = vf.VeFaaSProvider()
    with pytest.raises(base.ProviderUnavailableError) as excinfo:
        provider.create(run_id="run-a1", profile=StubProfile(network="allowlist"),
                        env=make_env(), engine_root="/engine")
    assert "allowlist" in str(excinfo.value).lower()
    with pytest.raises(base.ProviderUnavailableError) as excinfo:
        provider.create(run_id="run-a2",
                        profile=StubProfile(provider_options={"spec-unknown": 1}),
                        env=make_env(), engine_root="/engine")
    assert "spec-unknown" in str(excinfo.value)
    assert fake.calls == []


@pytest.mark.parametrize("options,env_override,expected", [
    ({}, {"MO_SANDBOX_MAX_AGE": "7200"}, 120),
    ({"timeout_minutes": 1}, {}, 3),
    ({"timeout_minutes": 99999}, {}, 1440),
])
def test_timeout_minutes_default_and_clamp(fake, options, env_override, expected):
    vf.VeFaaSProvider().spawn_sandbox(run_id="run-t",
                                      profile=StubProfile(provider_options=options),
                                      env=make_env(**env_override))
    created = FakeHTTP._payload(fake.control_calls("CreateSandbox")[0][1])
    assert created["Timeout"] == expected
    assert created["TimeoutUnit"] == "minute"


# --- Done When 7: run() and reap() -----------------------------------------------


def test_run_wraps_bash_lc_and_maps_timed_out(fake):
    provider = vf.VeFaaSProvider()
    fake.sandboxes["sbx-live"] = {"Status": "Running", "Metadata": {}}
    handle = provider.get_sandbox("sbx-live", make_env())
    fake.default_exec = {"exit_code": 7, "stdout": "out\n", "stderr": "err\n",
                         "status": "completed"}
    code, output = handle.run("echo hi", timeout=9)
    assert (code, output) == (7, "out\nerr\n")
    call = fake.data_calls("/v1/bash/exec")[0]
    payload = FakeHTTP._payload(call)
    assert payload["command"] == f"bash -lc {shlex.quote('echo hi')}"
    assert payload["timeout"] == 9 and payload["hard_timeout"] == 9
    assert call["headers"].get("X-Faas-Instance-Name") == "sbx-live"
    fake.exec_overrides["sleep-forever"] = {"exit_code": -1, "stdout": "", "stderr": "",
                                            "status": "timed_out"}
    assert handle.run("sleep-forever", timeout=5)[0] == 124


def test_reap_kills_only_older_than_max_age(fake):
    now = int(time.time())
    fake.sandboxes["sbx-old"] = {"Status": "Running", "Metadata": {
        "mo.sandbox": "1", "mo.provider": "vefaas", "mo.created": str(now - 72000)}}
    fake.sandboxes["sbx-new"] = {"Status": "Running", "Metadata": {
        "mo.sandbox": "1", "mo.provider": "vefaas", "mo.created": str(now)}}
    provider = vf.VeFaaSProvider()
    env = make_env()
    assert provider.reap(max_age_s=3600, dry_run=True, env=env) == ["sbx-old"]
    assert "KillSandbox" not in fake.actions()
    assert provider.reap(max_age_s=3600, dry_run=False, env=env) == ["sbx-old"]
    killed = [FakeHTTP._payload(call).get("SandboxId")
              for _, call in fake.control_calls("KillSandbox")]
    assert killed == ["sbx-old"]


def test_list_sandboxes_keeps_only_fully_labelled_and_reap_kills_only_them(fake):
    now = int(time.time())
    fake.sandboxes["sbx-ours"] = {"Status": "Running", "Metadata": {
        "mo.sandbox": "1", "mo.provider": "vefaas", "mo.created": str(now - 72000)}}
    fake.sandboxes["sbx-foreign"] = {"Status": "Running", "Metadata": {}}
    fake.sandboxes["sbx-other-cloud"] = {"Status": "Running", "Metadata": {
        "mo.sandbox": "1", "mo.provider": "daytona", "mo.created": str(now - 72000)}}
    fake.sandboxes["sbx-unlabelled"] = {"Status": "Running", "Metadata": {
        "mo.provider": "vefaas", "mo.created": str(now - 72000)}}
    fake.ignore_list_filter = True  # the server returns everything in the app
    provider = vf.VeFaaSProvider()
    env = make_env()
    assert [s.id for s in provider.list_sandboxes(env)] == ["sbx-ours"]
    assert provider.reap(max_age_s=3600, dry_run=True, env=env) == ["sbx-ours"]
    assert fake.control_calls("KillSandbox") == []
    assert provider.reap(max_age_s=3600, dry_run=False, env=env) == ["sbx-ours"]
    killed = [FakeHTTP._payload(call).get("SandboxId")
              for _, call in fake.control_calls("KillSandbox")]
    assert killed == ["sbx-ours"]


def test_reap_fails_open_without_credentials(fake):
    assert vf.VeFaaSProvider().reap(max_age_s=3600, dry_run=False, env={}) == []
    assert fake.calls == []


# --- error envelope on 4xx (BytePlus sends errors as 4xx, not 200) -------------


def test_not_found_error_envelope_on_http_404_is_gone(fake):
    provider = vf.VeFaaSProvider()
    fake.describe_error_code = "SandboxNotFound"
    fake.error_status = 404
    assert provider.get_sandbox("sbx-gone", make_env()) is None


def test_other_error_envelope_on_http_400_names_code(fake):
    provider = vf.VeFaaSProvider()
    fake.sandboxes["sbx-live"] = {"Status": "Running", "Metadata": {}}
    handle = provider.get_sandbox("sbx-live", make_env())
    fake.kill_error_code = "PermissionDenied"
    fake.error_status = 400
    with pytest.raises(base.ProviderUnavailableError) as excinfo:
        handle.delete(wait=True)
    message = str(excinfo.value)
    assert "PermissionDenied" in message
    assert AK not in message and SK not in message


def test_http_4xx_without_error_envelope_names_status(fake):
    provider = vf.VeFaaSProvider()
    fake.sandboxes["sbx-live"] = {"Status": "Running", "Metadata": {}}
    handle = provider.get_sandbox("sbx-live", make_env())
    fake.kill_error_code = "Whatever"
    fake.error_status = 404
    fake.error_raw = b"<html>Not Found</html>"
    with pytest.raises(base.ProviderUnavailableError) as excinfo:
        handle.delete(wait=True)
    assert "HTTP 404" in str(excinfo.value)


# --- the _http seam maps socket errors, never a raw TimeoutError ----------------


@pytest.mark.parametrize("exc", [
    TimeoutError("timed out"),
    ConnectionResetError("connection reset"),
    http.client.RemoteDisconnected("remote closed"),
])
def test_http_maps_socket_errors_to_provider_unavailable(monkeypatch, exc):
    def boom(request, **kwargs):
        raise exc
    monkeypatch.setattr("urllib.request.urlopen", boom)
    with pytest.raises(base.ProviderUnavailableError) as excinfo:
        vf._http("POST", f"{BASE}/v1/bash/exec", headers={}, body=b"{}", timeout=5.0)
    message = str(excinfo.value)
    assert AK not in message and SK not in message and GW not in message


# --- exec result parsing --------------------------------------------------------


def test_exec_non_json_200_raises(fake):
    provider = vf.VeFaaSProvider()
    fake.sandboxes["sbx-live"] = {"Status": "Running", "Metadata": {}}
    handle = provider.get_sandbox("sbx-live", make_env())
    fake.exec_raw = b"<html>gateway</html>"
    with pytest.raises(base.ProviderUnavailableError):
        handle.run("echo hi", timeout=9)


def test_exec_running_with_null_exit_code_is_not_success(fake):
    provider = vf.VeFaaSProvider()
    fake.sandboxes["sbx-live"] = {"Status": "Running", "Metadata": {}}
    handle = provider.get_sandbox("sbx-live", make_env())
    fake.default_exec = {"exit_code": None, "stdout": "partial", "stderr": "",
                         "status": "running"}
    code, out = handle.run("long-cmd", timeout=9)
    assert code != 0
    assert out == "partial"


# --- find_run_sandbox never trusts the ListSandboxes Metadata filter ------------


def test_find_run_sandbox_returns_only_matching_labels(fake):
    provider = vf.VeFaaSProvider()
    fake.sandboxes["sbx-mine"] = {"Status": "Running", "Metadata": {
        "mo.sandbox": "1", "mo.provider": "vefaas", "mo.run": "run-mine"}}
    handle = provider.find_run_sandbox(run_id="run-mine", env=make_env())
    assert handle is not None and handle.id == "sbx-mine"


def test_find_run_sandbox_skips_foreign_labels_when_filter_ignored(fake):
    provider = vf.VeFaaSProvider()
    fake.ignore_list_filter = True
    fake.sandboxes["sbx-other"] = {"Status": "Running", "Metadata": {
        "mo.sandbox": "1", "mo.provider": "vefaas", "mo.run": "run-other"}}
    assert provider.find_run_sandbox(run_id="run-mine", env=make_env()) is None


# --- the gateway key pair fails closed -------------------------------------------


@pytest.mark.parametrize("over", [
    {"BYTEPLUS_VEFAAS_ACCESS_HEADER": "X-Api-Key"},
    {"BYTEPLUS_VEFAAS_SANDBOX_ACCESS_TOKEN": GW},
])
def test_half_configured_gateway_pair_fails_closed(fake, tmp_path, over):
    env = make_env(MINI_ORK_HOME=str(tmp_path / "home"), **over)
    with pytest.raises(base.ProviderUnavailableError):
        _create(env=env)
    assert fake.calls == []


def test_optional_secret_swallows_only_missing(monkeypatch):
    def missing(key, env, *, provider):
        raise base.ProviderSecretMissing(f"node provider 'vefaas' needs {key}: set it")
    monkeypatch.setattr(vf, "resolve_provider_secret", missing)
    assert vf._optional_secret("BYTEPLUS_SESSION_TOKEN", {}) == ""

    def broken(key, env, *, provider):
        raise base.ProviderUnavailableError(
            f"node provider 'vefaas': secret vault unusable while resolving {key}")
    monkeypatch.setattr(vf, "resolve_provider_secret", broken)
    with pytest.raises(base.ProviderUnavailableError):
        vf._optional_secret("BYTEPLUS_SESSION_TOKEN", {})


# --- pagination bounds ------------------------------------------------------------


def test_list_sandboxes_pagination_stops_on_total(fake):
    provider = vf.VeFaaSProvider()
    for i in range(100):
        fake.sandboxes[f"sbx-{i:03d}"] = {"Status": "Running", "Metadata": {
            "mo.sandbox": "1", "mo.provider": "vefaas"}}
    fake.ignore_page_number = True
    found = list(provider.list_sandboxes(make_env()))
    assert len(found) == 100
    assert len(fake.control_calls("ListSandboxes")) == 1


def test_list_sandboxes_pagination_stops_on_repeated_page_without_total(fake):
    provider = vf.VeFaaSProvider()
    for i in range(100):
        fake.sandboxes[f"sbx-{i:03d}"] = {"Status": "Running", "Metadata": {
            "mo.sandbox": "1", "mo.provider": "vefaas"}}
    fake.ignore_page_number = True
    fake.omit_total = True
    found = list(provider.list_sandboxes(make_env()))
    assert len(found) == 100
    assert len(fake.control_calls("ListSandboxes")) == 2


# --- background start and spawn fail-fast ----------------------------------------


def test_start_background_raises_on_nonzero_exit(fake):
    provider = vf.VeFaaSProvider()
    fake.sandboxes["sbx-live"] = {"Status": "Running", "Metadata": {}}
    handle = provider.get_sandbox("sbx-live", make_env())
    fake.exec_overrides["nohup"] = {"exit_code": 127, "stdout": "",
                                    "stderr": "nohup: not found\n", "status": "completed"}
    with pytest.raises(base.ProviderUnavailableError) as excinfo:
        handle.start_background("node_agent --serve")
    assert "127" in str(excinfo.value)


def test_spawn_fails_fast_on_terminal_state(fake):
    fake.create_statuses = ["failed"]
    with pytest.raises(base.ProviderUnavailableError) as excinfo:
        vf.VeFaaSProvider().spawn_sandbox(run_id="run-t", profile=StubProfile(),
                                          env=make_env())
    assert "terminal" in str(excinfo.value)


def test_create_sandbox_empty_id_fails_closed(fake):
    fake.create_id = ""
    with pytest.raises(base.ProviderUnavailableError):
        vf.VeFaaSProvider().spawn_sandbox(run_id="run-e", profile=StubProfile(),
                                          env=make_env())
