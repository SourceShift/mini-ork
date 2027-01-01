"""OpenAPI → MCP bridge: the stdio server, `import-openapi` and `mcp test`.

Every test drives the real contract: the server is spawned as a subprocess,
speaks JSON-RPC 2.0 over stdio, and calls a loopback ``http.server`` standing in
for the REST API. Nothing reaches the network, no fixture may skip, and the CLI
runs with every state dir pointed at a tmp home so the operator's ``.mini-ork``
is never touched.
"""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from mini_ork.dispatch import mcp_registry

REPO_ROOT = Path(__file__).resolve().parents[2]
PETSTORE_SPEC = REPO_ROOT / "tests" / "fixtures" / "openapi" / "petstore-mini.yaml"
INTERP = Path(sys.executable)
TOOL_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
SECRET_SENTINEL = "spec-secret-token-do-not-write"

# A spec whose path parameters, an operation parameter and a requestBody are
# all `$ref`s rather than inline objects, plus a remote-ref operation (skipped)
# and a self-referential schema (must not fan out).
REF_SPEC_YAML = """
openapi: 3.0.3
info:
  title: Ref Fixture API
  version: 1.0.0
paths:
  /pets/{petId}:
    parameters:
      - $ref: '#/components/parameters/PetId'
    get:
      operationId: getPetByRef
      parameters:
        - $ref: '#/components/parameters/Trace'
      responses:
        "200":
          description: ok
  /orders:
    post:
      operationId: createOrder
      requestBody:
        $ref: '#/components/requestBodies/Order'
      responses:
        "201":
          description: created
  /remote:
    get:
      operationId: getRemoteRef
      parameters:
        - $ref: 'https://example.invalid/params.yaml#/Remote'
      responses:
        "200":
          description: ok
  /cyclic:
    get:
      operationId: getCyclic
      parameters:
        - name: n
          in: query
          schema:
            $ref: '#/components/schemas/Node'
      responses:
        "200":
          description: ok
components:
  parameters:
    PetId:
      name: petId
      in: path
      required: true
      schema:
        type: string
    Trace:
      name: X-Trace
      in: header
      schema:
        type: string
  requestBodies:
    Order:
      required: true
      content:
        application/json:
          schema:
            $ref: '#/components/schemas/Order'
  schemas:
    Order:
      type: object
      properties:
        item:
          type: string
    Node:
      type: object
      properties:
        label:
          type: string
        next:
          $ref: '#/components/schemas/Node'
"""

# A clean operationId, a dirty one, and two operations with no operationId.
SANITIZE_SPEC_YAML = """
openapi: 3.0.3
info:
  title: Sanitize Fixture API
  version: 1.0.0
paths:
  /clean:
    get:
      operationId: get_clean
      responses:
        "200":
          description: ok
  /dirty:
    get:
      operationId: "get dirty thing!!"
      responses:
        "200":
          description: ok
  /anon-a:
    get:
      responses:
        "200":
          description: ok
  /anon-b:
    get:
      responses:
        "200":
          description: ok
"""

# `a_b` and `a.b` both sanitise to `a_b`: the second loses to the collision.
COLLISION_SPEC_YAML = """
openapi: 3.0.3
info:
  title: Collision Fixture API
  version: 1.0.0
paths:
  /a:
    get:
      operationId: a_b
      responses:
        "200":
          description: ok
  /b:
    get:
      operationId: a.b
      responses:
        "200":
          description: ok
"""


# ── spec helpers ─────────────────────────────────────────────────────────────


def parse_spec(path: Path) -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


def operations(spec: dict) -> dict[tuple[str, str], dict]:
    found: dict[tuple[str, str], dict] = {}
    for path, item in (spec.get("paths") or {}).items():
        if not isinstance(item, dict):
            continue
        for method in ("get", "put", "post", "delete", "options", "head", "patch", "trace"):
            if isinstance(item.get(method), dict):
                found[(method, path)] = item[method]
    return found


def operation_ids(spec: dict, methods: tuple[str, ...]) -> list[str]:
    return [
        op["operationId"]
        for (method, _path), op in operations(spec).items()
        if method in methods and op.get("operationId")
    ]


def first_get_with_path_param(spec: dict) -> tuple[str, str, str]:
    for (method, path), op in sorted(operations(spec).items()):
        if method != "get":
            continue
        for param in op.get("parameters") or []:
            if param.get("in") == "path":
                return op.get("operationId") or "", path, param["name"]
    raise AssertionError("fixture has no GET with a path parameter")


def write_spec(tmp_path: Path, text: str, name: str = "spec.yaml") -> Path:
    path = tmp_path / name
    path.write_text(text.strip() + "\n", encoding="utf-8")
    return path


# ── loopback REST API fixture ────────────────────────────────────────────────


class _ApiHandler(BaseHTTPRequestHandler):
    """Records hits; ``hop`` -> 302, ``404`` -> 404, else echoes the request."""

    def log_message(self, fmt: str, *args: object) -> None:
        pass

    def _record(self) -> urllib.parse.SplitResult:
        parsed = urllib.parse.urlsplit(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        with self.server.lock:
            self.server.requests.append(
                {"method": self.command, "path": self.path, "raw_body": raw,
                 "headers": {k.lower(): v for k, v in self.headers.items()}}
            )
        return parsed

    def _send(self, status: int, body: bytes, content_type: str,
              extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _route(self) -> None:
        parsed = self._record()
        segments = [part for part in parsed.path.split("/") if part]
        if segments and segments[-1] == "hop":
            self._send(302, b"moved", "text/plain", {"Location": "/landing"})
        elif segments and segments[-1] == "404":
            self._send(404, json.dumps({"error": "no such thing"}).encode(), "application/json")
        else:
            self._send(
                200,
                json.dumps({"server": "spec-fixture", "method": self.command,
                            "path": parsed.path, "query": parsed.query or ""}).encode(),
                "application/json",
            )

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = _route


class ApiServer:
    def __init__(self) -> None:
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _ApiHandler)
        self._httpd.daemon_threads = True
        self._httpd.requests = []
        self._httpd.lock = threading.Lock()
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._httpd.server_address[1]}"

    @property
    def requests(self) -> list[dict]:
        with self._httpd.lock:
            return list(self._httpd.requests)

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


@pytest.fixture
def api_server():
    server = ApiServer()
    yield server
    server.close()


@pytest.fixture(scope="session")
def pybin(tmp_path_factory):
    """A bin dir whose ``python3`` is the interpreter running these tests."""
    bindir = tmp_path_factory.mktemp("pybin")
    link = bindir / "python3"
    link.symlink_to(INTERP)
    return bindir


# ── environments ─────────────────────────────────────────────────────────────


def _repo_on_path(env: dict[str, str]) -> dict[str, str]:
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(REPO_ROOT) + (os.pathsep + existing if existing else "")
    return env


def server_env(extra: dict[str, str] | None = None,
               unset: tuple[str, ...] = ()) -> dict[str, str]:
    env = _repo_on_path(dict(os.environ))
    for name in unset:
        env.pop(name, None)
    env.update(extra or {})
    return env


def cli_env(home: Path, pybin: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = _repo_on_path(dict(os.environ))
    env.update(
        {
            "MINI_ORK_PROJECT_HOME": str(home),
            "MINI_ORK_HOME": str(home),
            "MINI_ORK_RUN_DIR": str(home),
            "MINI_ORK_ROOT": str(REPO_ROOT),
            "MINI_ORK_ENGINE_ROOT": str(REPO_ROOT),
            "MINI_ORK_TARGET_REPO": str(REPO_ROOT),
            "MINI_ORK_VENV_ACTIVE": "1",
            "PATH": os.fspath(pybin) + os.pathsep + env.get("PATH", ""),
        }
    )
    env.update(extra or {})
    return env


def run_cli(args: list[str], env: dict[str, str], timeout: float = 90.0):
    return subprocess.run(
        [os.fspath(INTERP), os.fspath(REPO_ROOT / "bin" / "mini-ork"), *args],
        env=env, cwd=os.fspath(REPO_ROOT), capture_output=True, text=True, timeout=timeout,
    )


def registry_file(home: Path) -> Path:
    return home / "config" / "mcp_servers.json"


def registry_entries(home: Path) -> dict:
    path = registry_file(home)
    if not path.is_file():
        return {}
    return (json.loads(path.read_text(encoding="utf-8")).get("mcpServers") or {})


def write_registry_entry(home: Path, name: str, entry: dict) -> None:
    mcp_registry.write_entry(
        name, entry,
        env={"MINI_ORK_HOME": str(home), "MINI_ORK_RUN_DIR": str(home),
             "MINI_ORK_ROOT": str(REPO_ROOT)},
    )


# ── JSON-RPC stdio client ────────────────────────────────────────────────────


def server_argv(spec: Path, base_url: str, *flags: str) -> list[str]:
    return [os.fspath(INTERP), "-m", "mini_ork.dispatch.openapi_mcp",
            "--spec", os.fspath(spec), "--base-url", base_url, *flags]


class StdioClient:
    def __init__(self, argv: list[str], env: dict[str, str], timeout: float = 10.0) -> None:
        self.timeout = timeout
        self.proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=os.fspath(REPO_ROOT), env=env, text=True, bufsize=1,
        )
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._stderr: list[str] = []
        for stream, sink in ((self.proc.stdout, self._lines), (self.proc.stderr, self._stderr)):
            threading.Thread(target=self._pump, args=(stream, sink), daemon=True).start()

    @staticmethod
    def _pump(stream, sink) -> None:
        for line in stream or []:
            if isinstance(sink, list):
                sink.append(line)
            else:
                sink.put(line)
        if not isinstance(sink, list):
            sink.put(None)

    def stderr_text(self) -> str:
        return "".join(self._stderr)

    def wait_for_stderr(self, text: str) -> None:
        """stderr arrives on its own thread, so it can trail a reply on stdout."""
        deadline = time.monotonic() + self.timeout
        while text not in self.stderr_text():
            assert time.monotonic() < deadline, f"{text!r} not in stderr: {self.stderr_text()!r}"
            time.sleep(0.02)

    def send(self, message: dict) -> None:
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def read(self, timeout: float | None = None) -> dict:
        try:
            line = self._lines.get(timeout=timeout or self.timeout)
        except queue.Empty as exc:
            raise AssertionError(
                f"no protocol line within {timeout or self.timeout}s; stderr:\n{self.stderr_text()}"
            ) from exc
        if line is None:
            raise AssertionError(f"server closed stdout; stderr:\n{self.stderr_text()}")
        return json.loads(line.strip())

    def request(self, message: dict) -> dict:
        self.send(message)
        response = self.read()
        assert "id" in response, response
        return response

    def initialize(self) -> dict:
        response = self.request(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                        "clientInfo": {"name": "unit-test", "version": "0"}}}
        )
        assert "error" not in response, response
        return response["result"]

    def handshake(self) -> dict:
        result = self.initialize()
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return result

    def tools(self) -> list[dict]:
        response = self.request({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        assert "error" not in response, response
        return response["result"]["tools"]

    def call(self, name: str, arguments: dict) -> dict:
        response = self.request(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": name, "arguments": arguments}}
        )
        assert "error" not in response, response
        return response["result"]

    def close(self) -> None:
        if self.proc.poll() is None:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass

    def __enter__(self) -> "StdioClient":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def start_server(spec: Path, base_url: str, *flags: str,
                 extra: dict[str, str] | None = None,
                 unset: tuple[str, ...] = ()) -> StdioClient:
    return StdioClient(server_argv(spec, base_url, *flags), server_env(extra, unset))


def expect_startup_failure(argv: list[str], env: dict[str, str],
                           timeout: float = 15.0) -> tuple[int, str, str]:
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, cwd=os.fspath(REPO_ROOT),
                            env=env, text=True)
    try:
        out, err = proc.communicate(input="", timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise AssertionError(f"server did not refuse startup within {timeout}s")
    return proc.returncode, out or "", err or ""


# ── fixture shape and protocol ───────────────────────────────────────────────


def test_fixture_spec_shape():
    assert PETSTORE_SPEC.is_file(), PETSTORE_SPEC
    spec = parse_spec(PETSTORE_SPEC)
    gets = [op for (method, _p), op in operations(spec).items() if method == "get"]
    posts = [op for (method, _p), op in operations(spec).items() if method == "post"]
    assert len(gets) == 2 and len(posts) == 1
    body = posts[0]["requestBody"]["content"]["application/json"]["schema"]
    assert body.get("$ref", "").startswith("#/components/")


def test_initialize_returns_protocol_fields(api_server):
    with start_server(PETSTORE_SPEC, api_server.base_url) as client:
        result = client.initialize()
        for field in ("protocolVersion", "capabilities", "serverInfo"):
            assert field in result, result
        assert isinstance(result["capabilities"].get("tools"), dict)


def test_unknown_method_returns_minus_32601(api_server):
    with start_server(PETSTORE_SPEC, api_server.base_url) as client:
        client.handshake()
        response = client.request(
            {"jsonrpc": "2.0", "id": 11, "method": "no/such/method", "params": {}}
        )
        assert response["error"]["code"] == -32601


def test_tools_list_readonly_default_and_allow_writes(api_server):
    spec = parse_spec(PETSTORE_SPEC)
    get_ids = sorted(operation_ids(spec, ("get",)))
    all_ids = sorted(operation_ids(spec, ("get", "post")))
    with start_server(PETSTORE_SPEC, api_server.base_url) as client:
        client.handshake()
        names = sorted(tool["name"] for tool in client.tools())
        assert names == get_ids, names
        assert all(TOOL_NAME_RE.match(name) for name in names)
    with start_server(PETSTORE_SPEC, api_server.base_url, "--allow-writes") as client:
        client.handshake()
        names = sorted(tool["name"] for tool in client.tools())
        assert names == all_ids, names


def test_inputschema_carries_params_and_resolved_ref(api_server):
    spec = parse_spec(PETSTORE_SPEC)
    with start_server(PETSTORE_SPEC, api_server.base_url, "--allow-writes") as client:
        client.handshake()
        tools = {tool["name"]: tool for tool in client.tools()}
        seen_path = seen_query = seen_body = False
        for (_method, _path), op in operations(spec).items():
            op_id = op.get("operationId")
            if not op_id or op_id not in tools:
                continue
            schema = tools[op_id]["inputSchema"]
            properties = schema["properties"]
            for param in op.get("parameters") or []:
                assert param["name"] in properties, (op_id, param)
                if param.get("required") and param["in"] in ("path", "query"):
                    assert param["name"] in (schema.get("required") or [])
                seen_path |= param["in"] == "path"
                seen_query |= param["in"] == "query"
            if "application/json" in (op.get("requestBody") or {}).get("content", {}):
                assert "body" in properties
                seen_body = True
        assert seen_path and seen_query and seen_body
        dump = json.dumps(tools)
        assert '"$ref"' not in dump
        assert '"name"' in dump and '"tag"' in dump


def test_tools_call_returns_fixture_body(api_server):
    spec = parse_spec(PETSTORE_SPEC)
    op_id, template, param = first_get_with_path_param(spec)
    with start_server(PETSTORE_SPEC, api_server.base_url) as client:
        client.handshake()
        result = client.call(op_id, {param: "7"})
        assert result["isError"] is False, result
        assert result["content"][0]["type"] == "text"
        body = json.loads(result["content"][0]["text"])
        expected = template.replace("{%s}" % param, "7")
        assert body["server"] == "spec-fixture"
        assert body["path"] == expected, body
        hits = api_server.requests
        assert len(hits) == 1 and hits[0]["path"] == expected, hits


def test_missing_required_argument_makes_no_http_request(api_server):
    spec = parse_spec(PETSTORE_SPEC)
    op_id, _template, _param = first_get_with_path_param(spec)
    with start_server(PETSTORE_SPEC, api_server.base_url) as client:
        client.handshake()
        result = client.call(op_id, {})
        assert result["isError"] is True, result
        assert result["content"], result
    assert api_server.requests == [], api_server.requests


def test_http_404_is_error_with_body(api_server):
    spec = parse_spec(PETSTORE_SPEC)
    op_id, _template, param = first_get_with_path_param(spec)
    with start_server(PETSTORE_SPEC, api_server.base_url) as client:
        client.handshake()
        result = client.call(op_id, {param: "404"})
        assert result["isError"] is True, result
        assert "no such thing" in json.dumps(result), result


def test_auth_env_sends_bearer_and_fails_closed_when_unset(api_server):
    with start_server(PETSTORE_SPEC, api_server.base_url, "--auth-env", "TOKEN_X",
                      extra={"TOKEN_X": "bearer-value-xyz"}) as client:
        client.handshake()
        spec = parse_spec(PETSTORE_SPEC)
        op_id, _template, param = first_get_with_path_param(spec)
        client.call(op_id, {param: "1"})
        assert api_server.requests[-1]["headers"].get("authorization") == "Bearer bearer-value-xyz"

    rc, _out, err = expect_startup_failure(
        server_argv(PETSTORE_SPEC, api_server.base_url, "--auth-env", "TOKEN_X"),
        server_env(unset=("TOKEN_X",)),
    )
    assert rc == 2, (rc, err)
    assert "TOKEN_X" in err, err


def test_nonloopback_http_base_url_refused():
    rc, _out, err = expect_startup_failure(
        server_argv(PETSTORE_SPEC, "http://api.example.invalid/v1"), server_env()
    )
    assert rc != 0
    assert err.strip()


def test_probe_server_contract_and_drives_real_server(api_server):
    import inspect

    from mini_ork.dispatch.mcp_probe import McpProbeError, probe_server

    parameters = inspect.signature(probe_server).parameters
    assert "argv_or_entry" in parameters
    for name, default in (("call", None), ("timeout", 30)):
        param = parameters[name]
        assert param.kind is inspect.Parameter.KEYWORD_ONLY
        assert param.default == default

    result = probe_server(server_argv(PETSTORE_SPEC, api_server.base_url), timeout=15)
    dump = json.dumps(result)
    for name in operation_ids(parse_spec(PETSTORE_SPEC), ("get",)):
        assert name in dump, dump

    with pytest.raises(McpProbeError) as info:
        probe_server({"type": "http", "url": "http://127.0.0.1:9/mcp"})
    assert info.value.exit_code == 2
    assert "mcp test supports stdio servers" in str(info.value)


# ── contract items beyond the Done When list ─────────────────────────────────


def test_ref_parameter_and_request_body_resolved(api_server, tmp_path):
    """A `$ref` parameter / requestBody is inlined, with `required` honoured."""
    spec_path = write_spec(tmp_path, REF_SPEC_YAML)
    with start_server(spec_path, api_server.base_url, "--allow-writes") as client:
        client.handshake()
        tools = {tool["name"]: tool for tool in client.tools()}

        get_schema = tools["getPetByRef"]["inputSchema"]
        assert "petId" in get_schema["properties"], get_schema
        assert "petId" in (get_schema.get("required") or []), get_schema
        assert "X-Trace" in get_schema["properties"], get_schema

        order_schema = tools["createOrder"]["inputSchema"]
        assert "body" in order_schema["properties"], order_schema
        assert "body" in (order_schema.get("required") or []), order_schema
        assert "item" in json.dumps(order_schema), "the requestBody schema must be resolved"

        # The required path parameter now comes from the $ref: omitting it must
        # fail before the network, not leave `{petId}` in the URL.
        result = client.call("getPetByRef", {})
        assert result["isError"] is True, result
        assert api_server.requests == [], api_server.requests

        result = client.call("getPetByRef", {"petId": "9"})
        assert result["isError"] is False, result
        assert api_server.requests[-1]["path"] == "/pets/9", api_server.requests[-1]


def test_remote_ref_skipped_and_cyclic_ref_bounded(api_server, tmp_path):
    """A remote `$ref` skips its operation; a cyclic local one resolves safely."""
    spec_path = write_spec(tmp_path, REF_SPEC_YAML)
    with start_server(spec_path, api_server.base_url) as client:
        client.handshake()
        tools = {tool["name"]: tool for tool in client.tools()}
        assert "getRemoteRef" not in tools, tools.keys()
        client.wait_for_stderr("getRemoteRef")
        for survivor in ("getPetByRef", "getCyclic"):
            assert survivor in tools, tools.keys()
        dump = json.dumps(tools)
        assert '"$ref"' not in dump, "an unresolved $ref reached the wire"
        assert "label" in json.dumps(tools["getCyclic"]["inputSchema"])


def test_include_limits_tools(api_server):
    with start_server(PETSTORE_SPEC, api_server.base_url, "--include", "getPet") as client:
        client.handshake()
        assert [tool["name"] for tool in client.tools()] == ["getPet"]


def test_header_env_sends_configured_header(api_server):
    with start_server(PETSTORE_SPEC, api_server.base_url,
                      "--header-env", "X-Tenant=TENANT_X",
                      extra={"TENANT_X": "tenant-42"}) as client:
        client.handshake()
        client.call("getPet", {"petId": "1"})
        assert api_server.requests[-1]["headers"].get("x-tenant") == "tenant-42"


def test_redirects_not_followed(api_server):
    with start_server(PETSTORE_SPEC, api_server.base_url) as client:
        client.handshake()
        result = client.call("getPet", {"petId": "hop"})  # fixture answers 302
        assert [hit["path"] for hit in api_server.requests] == ["/pets/hop"]
        assert result["isError"] is False, result
        assert result["content"][0]["text"] == "moved", result


def test_url_encoding_and_json_body(api_server):
    with start_server(PETSTORE_SPEC, api_server.base_url, "--allow-writes") as client:
        client.handshake()
        client.call("getPet", {"petId": "a b&c=d"})
        hit = api_server.requests[-1]
        assert hit["path"] == "/pets/a%20b%26c%3Dd", hit["path"]

        payload = {"name": "n", "tag": "t"}
        result = client.call("createPet", {"body": payload})
        last = api_server.requests[-1]
        assert last["method"] == "POST"
        assert "application/json" in last["headers"].get("content-type", "")
        assert json.loads(last["raw_body"]) == payload
        assert result["isError"] is False, result


def test_tool_names_sanitized(api_server, tmp_path):
    spec_path = write_spec(tmp_path, SANITIZE_SPEC_YAML, "sanitize.yaml")
    with start_server(spec_path, api_server.base_url) as client:
        client.handshake()
        names = [tool["name"] for tool in client.tools()]
        assert len(names) == 4, names
        assert all(TOOL_NAME_RE.match(name) for name in names), names
        assert "get_clean" in names
        assert len(set(names)) == len(names), names


def test_colliding_tool_name_skipped_and_logged(api_server, tmp_path):
    spec_path = write_spec(tmp_path, COLLISION_SPEC_YAML, "collision.yaml")
    with start_server(spec_path, api_server.base_url) as client:
        client.handshake()
        names = [tool["name"] for tool in client.tools()]
        assert names == ["a_b"], names
        client.wait_for_stderr("already used by")


def test_auth_value_with_newline_fails_closed_without_echoing(api_server):
    secret = "s3cr3t-value"
    rc, _out, err = expect_startup_failure(
        server_argv(PETSTORE_SPEC, api_server.base_url, "--auth-env", "TOKEN_NL"),
        server_env({"TOKEN_NL": secret + "\n"}),
    )
    assert rc == 2, (rc, err)
    assert "TOKEN_NL" in err, err
    assert secret not in err, f"the token value leaked into stderr: {err!r}"


def test_malformed_message_does_not_kill_server(api_server):
    with start_server(PETSTORE_SPEC, api_server.base_url) as client:
        client.handshake()
        # params as a list used to raise AttributeError and exit the server.
        response = client.request(
            {"jsonrpc": "2.0", "id": 21, "method": "tools/call", "params": ["oops"]}
        )
        assert response.get("id") == 21, response
        names = sorted(tool["name"] for tool in client.tools())
        assert "getPet" in names, names
        assert api_server.requests == [], api_server.requests


def test_header_argument_with_newline_rejected_without_request(api_server, tmp_path):
    spec_path = write_spec(tmp_path, REF_SPEC_YAML)
    with start_server(spec_path, api_server.base_url) as client:
        client.handshake()
        result = client.call("getPetByRef", {"petId": "1", "X-Trace": "bad\nvalue"})
        assert result["isError"] is True, result
        assert api_server.requests == [], api_server.requests


# ── mini-ork mcp import-openapi ──────────────────────────────────────────────


@pytest.fixture
def home(tmp_path):
    return tmp_path / "mini-ork-home"


def import_pets(home: Path, base_url: str, env: dict, *extra: str):
    return run_cli(
        ["mcp", "import-openapi", "pets", "--spec", os.fspath(PETSTORE_SPEC),
         "--base-url", base_url, *extra],
        env,
    )


def test_import_openapi_writes_entry_with_placeholder(home, api_server, pybin):
    env = cli_env(home, pybin, extra={"TOKEN_X": SECRET_SENTINEL})
    result = import_pets(home, api_server.base_url, env, "--auth-env", "TOKEN_X")
    assert result.returncode == 0, (result.stdout, result.stderr)
    for name in operation_ids(parse_spec(PETSTORE_SPEC), ("get",)):
        assert name in result.stdout, result.stdout

    entry = registry_entries(home)["pets"]
    assert entry["command"] == "python3"
    args = entry["args"]
    assert args[:2] == ["-m", "mini_ork.dispatch.openapi_mcp"]
    spec_flags = [args[i] for i in range(1, len(args)) if args[i - 1] == "--spec"]
    assert spec_flags and Path(spec_flags[0]).is_absolute()
    assert Path(spec_flags[0]).resolve() == PETSTORE_SPEC.resolve()
    url_flags = [args[i] for i in range(1, len(args)) if args[i - 1] == "--base-url"]
    assert url_flags == [api_server.base_url]
    assert entry["env"]["TOKEN_X"] == "${TOKEN_X}"

    raw = registry_file(home).read_text(encoding="utf-8")
    assert SECRET_SENTINEL not in raw
    assert SECRET_SENTINEL not in result.stdout + result.stderr


def test_import_existing_name_requires_replace(home, api_server, pybin):
    env = cli_env(home, pybin)
    assert import_pets(home, api_server.base_url, env).returncode == 0
    assert import_pets(home, api_server.base_url, env).returncode != 0
    assert import_pets(home, api_server.base_url, env, "--replace").returncode == 0
    assert "pets" in registry_entries(home)


def test_import_invalid_spec_writes_nothing(home, api_server, pybin):
    env = cli_env(home, pybin)
    broken = home.parent / "broken.yaml"
    broken.write_text("::: not an openapi document [\n", encoding="utf-8")
    empty = home.parent / "empty.yaml"
    empty.write_text("openapi: 3.0.3\ninfo: {title: empty, version: '1'}\npaths: {}\n",
                     encoding="utf-8")
    for spec in (broken, empty):
        result = run_cli(["mcp", "import-openapi", "pets", "--spec", os.fspath(spec),
                          "--base-url", api_server.base_url], env)
        assert result.returncode != 0, result.stdout
    assert "pets" not in registry_entries(home)


def test_mcp_list_shows_imported_entry(home, api_server, pybin):
    env = cli_env(home, pybin)
    assert import_pets(home, api_server.base_url, env).returncode == 0
    listing = run_cli(["mcp", "list"], env)
    assert listing.returncode == 0
    assert "pets" in listing.stdout


# ── mini-ork mcp test ────────────────────────────────────────────────────────


def test_mcp_test_lists_tools_exit_0(home, api_server, pybin):
    env = cli_env(home, pybin)
    assert import_pets(home, api_server.base_url, env).returncode == 0
    result = run_cli(["mcp", "test", "pets"], env, timeout=120)
    assert result.returncode == 0, (result.stdout, result.stderr)
    for name in operation_ids(parse_spec(PETSTORE_SPEC), ("get",)):
        assert name in result.stdout, result.stdout


def test_mcp_test_calls_tool_prints_body(home, api_server, pybin):
    env = cli_env(home, pybin, extra={"TOKEN_X": SECRET_SENTINEL})
    assert import_pets(home, api_server.base_url, env, "--auth-env", "TOKEN_X").returncode == 0
    op_id, _template, param = first_get_with_path_param(parse_spec(PETSTORE_SPEC))
    result = run_cli(["mcp", "test", "pets", "--tool", op_id,
                      "--args", json.dumps({param: 1})], env, timeout=120)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "spec-fixture" in result.stdout
    assert api_server.requests
    assert api_server.requests[-1]["headers"].get("authorization") == f"Bearer {SECRET_SENTINEL}"
    assert SECRET_SENTINEL not in result.stdout + result.stderr


def test_mcp_test_unknown_tool_exits_1(home, api_server, pybin):
    env = cli_env(home, pybin)
    assert import_pets(home, api_server.base_url, env).returncode == 0
    result = run_cli(["mcp", "test", "pets", "--tool", "not_a_tool", "--args", "{}"],
                     env, timeout=120)
    assert result.returncode == 1, result.stdout


def test_mcp_test_json_flag_prints_object(home, api_server, pybin):
    env = cli_env(home, pybin)
    assert import_pets(home, api_server.base_url, env).returncode == 0
    result = run_cli(["mcp", "test", "pets", "--json"], env, timeout=120)
    assert result.returncode == 0
    parsed = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    assert parsed and isinstance(parsed[-1], dict)


def test_mcp_test_json_iserror_still_exits_1(home, api_server, pybin):
    """`--json` does not exempt a tool result from the isError exit contract."""
    env = cli_env(home, pybin)
    assert import_pets(home, api_server.base_url, env).returncode == 0
    result = run_cli(["mcp", "test", "pets", "--tool", "getPet",
                      "--args", json.dumps({"petId": "404"}), "--json"],
                     env, timeout=120)
    assert result.returncode == 1, (result.stdout, result.stderr)
    parsed = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    assert parsed and parsed[-1]["call"]["isError"] is True, result.stdout


def test_child_stop_joins_its_pump_threads_before_closing_pipes():
    """stop() must join every pump: closing a pipe under a blocked reader races
    interpreter shutdown and aborts (``_enter_buffered_busy``, SIGABRT -6)."""
    from mini_ork.dispatch.mcp_probe import _Child

    joined: list[tuple[str, float | None]] = []

    class _RecordingThread:
        def __init__(self, name: str) -> None:
            self.name = name

        def is_alive(self) -> bool:
            return True

        def join(self, timeout: float | None = None) -> None:
            joined.append((self.name, timeout))

    class _DeadProc:
        stdin = None
        stdout = None
        stderr = None

        def poll(self) -> int:
            return 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

    child = object.__new__(_Child)
    child.proc = _DeadProc()
    child._threads = [_RecordingThread("stdout"), _RecordingThread("stderr")]

    child.stop()

    assert [name for name, _ in joined] == ["stdout", "stderr"]
    assert all(timeout == 5 for _, timeout in joined)


def test_stop_leaves_no_live_pump_after_a_timed_out_chatty_probe():
    """After a deadline miss on a chatty server, stop() must leave no daemon
    pump alive holding a buffered-pipe lock."""
    from mini_ork.dispatch.mcp_probe import McpProbeError, _Child

    script = (
        "import json, sys\n"
        "sys.stdin.readline()\n"
        "sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': "
        "{'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}}, "
        "'serverInfo': {'name': 'chatty', 'version': '1'}}}) + '\\n')\n"
        "sys.stdout.flush()\n"
        "while True:\n"
        "    sys.stdout.write(json.dumps({'jsonrpc': '2.0', "
        "'method': 'notifications/progress', 'params': {}}) + '\\n')\n"
        "    sys.stdout.flush()\n"
    )
    child = _Child([sys.executable, "-c", script], dict(os.environ))
    try:
        with pytest.raises(McpProbeError) as excinfo:
            child.request(
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                2,
                0.5,
            )
        assert "no response to request id 2" in str(excinfo.value)
    finally:
        child.stop()
    assert [thread.is_alive() for thread in child._threads] == [False, False]


def test_probe_request_deadline_bounds_chatty_server(home, pybin):
    """A server that streams notifications without ever answering must time out."""
    script = (
        "import json, sys\n"
        "sys.stdin.readline()\n"
        "sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': "
        "{'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}}, "
        "'serverInfo': {'name': 'chatty', 'version': '1'}}}) + '\\n')\n"
        "sys.stdout.flush()\n"
        "while True:\n"
        "    sys.stdout.write(json.dumps({'jsonrpc': '2.0', "
        "'method': 'notifications/progress', 'params': {}}) + '\\n')\n"
        "    sys.stdout.flush()\n"
    )
    write_registry_entry(home, "chatty",
                         {"command": str(INTERP), "args": ["-c", script]})
    started = time.monotonic()
    result = run_cli(["mcp", "test", "chatty", "--timeout", "2"],
                     cli_env(home, pybin), timeout=60)
    elapsed = time.monotonic() - started
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert elapsed < 30, f"the per-request deadline did not fire ({elapsed:.1f}s)"


def test_import_openapi_refuses_base_url_the_server_would(home, pybin):
    env = cli_env(home, pybin)
    for url in ("http://api.internal/v1", "ftp://api.internal/v1"):
        result = run_cli(["mcp", "import-openapi", "pets", "--spec", os.fspath(PETSTORE_SPEC),
                          "--base-url", url], env)
        assert result.returncode != 0, (url, result.stdout)
    assert "pets" not in registry_entries(home), registry_entries(home)


def test_import_openapi_passes_allow_insecure_http_through(home, pybin):
    env = cli_env(home, pybin)
    result = import_pets(home, "http://api.internal/v1", env, "--allow-insecure-http")
    assert result.returncode == 0, (result.stdout, result.stderr)
    args = registry_entries(home)["pets"]["args"]
    assert "--allow-insecure-http" in args, args


def test_mcp_test_http_entry_exits_2(home, api_server, pybin):
    write_registry_entry(home, "webhook", {"type": "http", "url": "http://127.0.0.1:9/mcp"})
    result = run_cli(["mcp", "test", "webhook"], cli_env(home, pybin), timeout=60)
    assert result.returncode == 2, result.stdout
    assert "mcp test supports stdio servers" in result.stdout + result.stderr


def test_mcp_test_garbage_handshake_exits_1_and_kills_child(home, api_server, pybin, tmp_path):
    pidfile = tmp_path / "garbage.pid"
    script = (
        "import os, sys, time\n"
        f"open({str(pidfile)!r}, 'w').write(str(os.getpid()))\n"
        "sys.stdout.write('this is not a json-rpc line\\n')\n"
        "sys.stdout.flush()\n"
        "time.sleep(120)\n"
    )
    write_registry_entry(home, "garbage",
                         {"command": str(INTERP), "args": ["-c", script]})
    # On a loaded machine the child can be killed before it has written its pid,
    # which leaves nothing to check: give it longer rather than fail.
    for limit in (4, 15, 45):
        started = time.monotonic()
        result = run_cli(["mcp", "test", "garbage", "--timeout", str(limit)],
                         cli_env(home, pybin), timeout=limit + 90)
        elapsed = time.monotonic() - started
        assert result.returncode == 1, result.stdout
        assert elapsed < limit + 26
        if pidfile.exists() and pidfile.read_text(encoding="utf-8").strip():
            break

    pid = int(pidfile.read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        state = subprocess.run(["ps", "-p", str(pid), "-o", "stat="],
                               capture_output=True, text=True, timeout=10).stdout.strip()
        assert state.startswith("Z"), f"child {pid} survived: {state!r}"


# ── usage text and docs ──────────────────────────────────────────────────────


def test_usage_gains_new_verbs_keeps_old():
    from mini_ork.cli import mcp_cmd

    usage = mcp_cmd._USAGE
    for verb in ("add", "list", "rm", "check", "launch", "proxy", "import-openapi", "test"):
        assert verb in usage, verb


def test_operator_doc_covers_flow():
    doc = REPO_ROOT / "docs" / "operator" / "mcp-openapi.md"
    text = doc.read_text(encoding="utf-8")
    for needle in ("import-openapi", "mcp test", "mcp_servers", "pets",
                   "--allow-writes", "${", "--auth-env"):
        assert needle in text, needle
