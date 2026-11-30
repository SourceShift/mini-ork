"""Second round of OpenAPI→MCP bridge low-finding regressions.

Kickoff: "param-default validation honours open and composed schemas; quieter,
no credential echo". Covers the kickoff's Done When list:

1. An open body schema (``additionalProperties`` absent, ``true`` or a schema)
   keeps a default that names no property, and the value reaches the request
   body; ``additionalProperties: false`` with no matching property drops it.
2. ``allOf``/``anyOf``/``oneOf`` branch properties (local ``$ref``s resolved,
   recursive graphs cycle-safe) accept defaults, as does a non-object body's
   declared parameter.
3. The "ignoring" line is one server-wide line, printed only when no selected
   operation accepts the default; per-operation injection never leaks a default
   into another tool's request.
4. A declared path/query/header parameter default is kept and sent when the
   caller omits it.
5. ``validate_base_url`` errors name the scheme only — never userinfo, a
   password or the full URL.
6. The ``error_code`` doc bullet matches the unchanged ``_extract_response``
   behaviour for a 2xx response with a missing code path.

Everything is hermetic: a loopback HTTP server, no network, no credentials.
"""

from __future__ import annotations

import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from mini_ork.dispatch.openapi_mcp import (
    OpenApiError,
    build_tools,
    call_tool,
    validate_base_url,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DOC_PATH = REPO_ROOT / "docs" / "operator" / "kb-connectors.md"

IGNORE_DEFAULT = "[openapi-mcp] ignoring --param-default"


# ── hermetic request recorder ────────────────────────────────────────────────


class _RecordingHandler(BaseHTTPRequestHandler):
    def _record_and_reply(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        self.server.requests.append(
            {
                "method": self.command,
                "path": self.path,
                "headers": {key.lower(): value for key, value in self.headers.items()},
                "body": raw.decode("utf-8", "replace"),
            }
        )
        payload = json.dumps({"ok": True}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = _record_and_reply
    do_POST = _record_and_reply

    def log_message(self, *args):  # keep test output clean
        pass


@pytest.fixture
def api_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _RecordingHandler)
    server.requests = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _base_url(server) -> str:
    return "http://127.0.0.1:%d" % server.server_address[1]


def _spec(paths, components=None):
    spec = {
        "openapi": "3.0.0",
        "info": {"title": "spec", "version": "1"},
        "paths": paths,
    }
    if components:
        spec["components"] = components
    return spec


def _body(schema, *, required=False):
    return {"required": required, "content": {"application/json": {"schema": schema}}}


def _ignoring_lines(stderr: str) -> list[str]:
    return [line for line in stderr.splitlines() if "ignoring --param-default" in line]


def _doc_bullets(doc: str) -> list[str]:
    bullets: list[list[str]] = []
    current: list[str] | None = None
    for line in doc.splitlines():
        if line.startswith("- "):
            if current:
                bullets.append(current)
            current = [line]
        elif current is not None:
            if line[:1] in {" ", "\t"} and line.strip():
                current.append(line)
            else:
                bullets.append(current)
                current = None
    if current:
        bullets.append(current)
    return [" ".join(" ".join(chunk).split()) for chunk in bullets]


# ── 1. open vs closed body schemas ───────────────────────────────────────────


@pytest.mark.parametrize(
    "additional",
    [
        {"type": "string"},
        True,
        None,
    ],
    ids=["schema", "literal-true", "absent"],
)
def test_open_body_keeps_unknown_default_and_sends_it(
    api_server, additional, capsys
):
    schema = {"type": "object"}
    if additional is not None:
        schema["additionalProperties"] = additional
    spec = _spec({
        "/things": {"post": {
            "operationId": "create_thing",
            "requestBody": _body(schema),
        }},
    })

    tools = build_tools(spec, allow_writes=True, param_defaults={"anything": "x"})

    assert len(tools) == 1
    assert tools[0].param_defaults == {"anything": "x"}
    assert _ignoring_lines(capsys.readouterr().err) == []
    result = call_tool(tools[0], {}, _base_url(api_server), {})
    assert result.get("isError") is not True
    assert json.loads(api_server.requests[0]["body"]) == {"anything": "x"}


def test_closed_body_without_a_matching_property_drops_the_default(capsys):
    spec = _spec({
        "/things": {"post": {
            "operationId": "create_thing",
            "requestBody": _body({
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "additionalProperties": False,
            }),
        }},
    })

    tools = build_tools(
        spec, allow_writes=True, param_defaults={"name": "n", "ghost": "g"}
    )

    assert len(tools) == 1
    assert tools[0].param_defaults == {"name": "n"}
    lines = _ignoring_lines(capsys.readouterr().err)
    assert len(lines) == 1 and "ghost" in lines[0]


@pytest.mark.parametrize("body_type", ["array", "string"])
def test_non_object_body_accepts_no_body_defaults(body_type, capsys):
    schema = {"type": body_type}
    if body_type == "array":
        schema["items"] = {"type": "string"}
    spec = _spec({
        "/probe": {"post": {
            "operationId": "probe_it",
            "parameters": [{"name": "q", "in": "query", "schema": {"type": "string"}}],
            "requestBody": _body(schema),
        }},
    })

    tools = build_tools(
        spec, allow_writes=True, param_defaults={"elem": "x", "q": "fallback"}
    )

    assert len(tools) == 1, "a non-object body must not kill the operation"
    assert tools[0].param_defaults == {"q": "fallback"}
    lines = _ignoring_lines(capsys.readouterr().err)
    assert len(lines) == 1 and "elem" in lines[0]


# ── 2. composed and recursive schemas ────────────────────────────────────────


def test_allof_ref_and_inline_properties_accept_defaults(capsys):
    spec = _spec(
        {"/merge": {"post": {
            "operationId": "merge_it",
            "requestBody": _body({
                "allOf": [
                    {"$ref": "#/components/schemas/Base"},
                    {"type": "object", "properties": {"extra": {"type": "string"}}},
                ],
            }),
        }}},
        components={"schemas": {
            "Base": {"type": "object", "properties": {"base_field": {"type": "string"}}},
        }},
    )

    tools = build_tools(
        spec, allow_writes=True, param_defaults={"base_field": "b", "extra": "e"}
    )

    assert len(tools) == 1
    assert tools[0].param_defaults == {"base_field": "b", "extra": "e"}
    assert _ignoring_lines(capsys.readouterr().err) == []


@pytest.mark.parametrize("combiner", ["oneOf", "anyOf"])
def test_oneof_anyof_branch_properties_accept_defaults(combiner, capsys):
    spec = _spec(
        {"/branch": {"post": {
            "operationId": "branch_it",
            "requestBody": _body({
                "type": "object",
                combiner: [
                    {"$ref": "#/components/schemas/Branch"},
                    {"type": "object", "properties": {"beta": {"type": "string"}}},
                ],
            }),
        }}},
        components={"schemas": {
            "Branch": {"type": "object", "properties": {"alpha": {"type": "string"}}},
        }},
    )

    tools = build_tools(
        spec, allow_writes=True, param_defaults={"alpha": "1", "beta": "2"}
    )

    assert len(tools) == 1
    assert tools[0].param_defaults == {"alpha": "1", "beta": "2"}
    assert _ignoring_lines(capsys.readouterr().err) == []


def test_recursive_ref_graph_is_cycle_safe(capsys):
    spec = _spec(
        {"/loop": {"post": {
            "operationId": "loop_it",
            "requestBody": _body({
                "allOf": [
                    {"$ref": "#/components/schemas/Node"},
                    {"type": "object", "properties": {"entry_field": {"type": "string"}}},
                ],
            }),
        }}},
        components={"schemas": {
            "Node": {
                "type": "object",
                "properties": {"node_field": {"type": "string"}},
                "allOf": [{"$ref": "#/components/schemas/Node"}],
            },
        }},
    )

    tools = build_tools(
        spec, allow_writes=True, param_defaults={"node_field": "n", "entry_field": "e"}
    )

    assert len(tools) == 1, "a self-referential schema must not kill the operation"
    assert tools[0].param_defaults == {"node_field": "n", "entry_field": "e"}
    assert _ignoring_lines(capsys.readouterr().err) == []


# ── 3. one server-wide "ignoring" line ──────────────────────────────────────


def test_ignoring_line_is_one_server_wide_and_defaults_do_not_leak(
    api_server, capsys
):
    spec = _spec({
        "/x": {"get": {"operationId": "op_x", "parameters": [
            {"name": "q", "in": "query", "schema": {"type": "string"}},
        ]}},
        "/y": {"get": {"operationId": "op_y"}},
    })
    base = _base_url(api_server)

    tools = {t.name: t for t in build_tools(spec, param_defaults={"q": "hello"})}
    assert tools["op_x"].param_defaults == {"q": "hello"}
    assert tools["op_y"].param_defaults == {}
    assert _ignoring_lines(capsys.readouterr().err) == []

    call_tool(tools["op_x"], {}, base, {})
    call_tool(tools["op_y"], {}, base, {})
    x_query = urllib.parse.parse_qs(
        urllib.parse.urlsplit(api_server.requests[0]["path"]).query
    )
    y_query = urllib.parse.parse_qs(
        urllib.parse.urlsplit(api_server.requests[1]["path"]).query
    )
    assert x_query.get("q") == ["hello"]
    assert "q" not in y_query

    build_tools(spec, param_defaults={"nope": "1"})
    assert _ignoring_lines(capsys.readouterr().err) == [
        "[openapi-mcp] ignoring --param-default nope: no selected operation accepts it"
    ]


def test_body_default_for_one_tool_is_not_injected_into_another(api_server, capsys):
    spec = _spec({
        "/a": {"post": {
            "operationId": "op_a",
            "requestBody": _body({
                "type": "object", "properties": {"a_field": {"type": "string"}},
            }),
        }},
        "/b": {"post": {
            "operationId": "op_b",
            "requestBody": _body({
                "type": "object", "properties": {"b_field": {"type": "string"}},
            }),
        }},
    })

    tools = {
        t.name: t
        for t in build_tools(
            spec, allow_writes=True, param_defaults={"a_field": "1", "b_field": "2"}
        )
    }
    assert tools["op_a"].param_defaults == {"a_field": "1"}
    assert tools["op_b"].param_defaults == {"b_field": "2"}
    assert _ignoring_lines(capsys.readouterr().err) == []

    base = _base_url(api_server)
    call_tool(tools["op_a"], {}, base, {})
    call_tool(tools["op_b"], {}, base, {})
    assert json.loads(api_server.requests[0]["body"]) == {"a_field": "1"}
    assert json.loads(api_server.requests[1]["body"]) == {"b_field": "2"}


# ── 4. declared parameter defaults ──────────────────────────────────────────


def test_declared_parameter_defaults_are_kept_and_sent(api_server, capsys):
    spec = _spec({"/items/{id}": {"get": {"operationId": "get_item", "parameters": [
        {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}},
        {"name": "q", "in": "query", "schema": {"type": "string"}},
        {"name": "X-Trace", "in": "header", "schema": {"type": "string"}},
    ]}}})

    tools = build_tools(
        spec, param_defaults={"id": "42", "q": "hello", "X-Trace": "t1"}
    )

    assert len(tools) == 1
    assert tools[0].param_defaults == {"id": "42", "q": "hello", "X-Trace": "t1"}
    assert _ignoring_lines(capsys.readouterr().err) == []

    call_tool(tools[0], {}, _base_url(api_server), {})
    request = api_server.requests[0]
    assert request["path"].startswith("/items/42")
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(request["path"]).query)
    assert query.get("q") == ["hello"]
    assert request["headers"].get("x-trace") == "t1"


# ── 5. base-url errors name the scheme only ─────────────────────────────────


def test_base_url_scheme_error_echoes_no_credential():
    with pytest.raises(OpenApiError) as excinfo:
        validate_base_url("ftp://alice:s3cr3t@host/v1")

    message = str(excinfo.value)
    assert "--base-url scheme ftp is not http(s)" in message
    for secret in ("s3cr3t", "alice", "ftp://alice:s3cr3t@host/v1", "@", "/v1"):
        assert secret not in message, secret

    with pytest.raises(OpenApiError) as excinfo:
        validate_base_url("gopher://api.example.com")
    message = str(excinfo.value)
    assert "gopher" in message
    assert "api.example.com" not in message


def test_plain_http_error_echoes_no_userinfo():
    with pytest.raises(OpenApiError) as excinfo:
        validate_base_url("http://bob:hunter2@api.example.com")

    message = str(excinfo.value)
    assert "hunter2" not in message
    assert "bob" not in message
    assert "bob:hunter2@api.example.com" not in message


def test_valid_base_urls_still_accepted():
    assert validate_base_url("https://api.example.com/v1") is None
    assert validate_base_url("http://127.0.0.1:8080") is None


# ── 6. doc bullet matches unchanged extract behaviour ───────────────────────


def test_error_code_doc_bullet_matches_extract_behaviour():
    doc = DOC_PATH.read_text(encoding="utf-8")
    bullet = next((b for b in _doc_bullets(doc) if "error_code" in b), None)
    assert bullet, "docs/operator/kb-connectors.md must keep an error_code bullet"
    low = bullet.lower()
    assert "missing" in low or "absent" in low
    assert any(
        signal in low
        for signal in ("not an error", "non-error", "nonerror", "mismatch",
                       "raw body", "raw json")
    )
    assert any(signal in low for signal in ("2xx", "200", "success"))
    assert "a missing or `null` code included" not in low
