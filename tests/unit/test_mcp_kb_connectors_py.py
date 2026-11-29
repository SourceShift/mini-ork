"""Knowledge-base connectors: Dify and RAGFlow templates, defaults, extraction.

Every probe drives the real surface — ``openapi_mcp.main`` over a scripted
JSON-RPC stdio session, or ``mini_ork.cli.mcp_cmd.main`` with a temporary
``MINI_ORK_HOME`` — against a loopback HTTP fixture. No network, no real
credentials; tokens exist only in the environment.
"""

from __future__ import annotations

import http.server
import io
import json
import os
import sys
import threading
from pathlib import Path

import pytest

import mini_ork
from mini_ork.cli import mcp_cmd
from mini_ork.dispatch import openapi_mcp

REPO = Path(mini_ork.__file__).resolve().parents[1]
TEMPLATES = REPO / "config" / "mcp-templates"

AUTH_VAR = "KB_TEST_KEY"
AUTH_VALUE = "kb-test-bearer-41c2"
DIFY_DATASET = "ds-77aa-0001"

DIFY_RECORDS = {
    "records": [
        {"score": 0.92, "segment": {"content": "Pricing is per seat.",
                                    "document": {"name": "guide.txt"}}},
        {"score": 0.71, "segment": {"content": "See the FAQ for volume deals.",
                                    "document": {"name": "faq.md"}}},
    ]
}
RAGFLOW_CHUNKS = {
    "code": 0,
    "data": {"chunks": [
        {"content": "Refunds within 30 days", "similarity": 0.87,
         "document_keyword": "handbook.md", "document_id": "d-1"},
    ]},
}


# ── loopback HTTP fixture ────────────────────────────────────────────────────


class LoopbackAPI:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.default: tuple[int, object] = (200, DIFY_RECORDS)
        self.queue: list[tuple[int, object]] = []
        self.port = 0

    def next_response(self) -> tuple[int, object]:
        if self.queue:
            return self.queue.pop(0)
        return self.default


def _handler(api: LoopbackAPI):
    class Handler(http.server.BaseHTTPRequestHandler):
        def _reply(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode("utf-8") if length else ""
            try:
                body = json.loads(raw) if raw else None
            except ValueError:
                body = raw
            api.requests.append({
                "method": self.command,
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "body": body,
            })
            status, payload = api.next_response()
            data = (payload.encode("utf-8") if isinstance(payload, str)
                    else json.dumps(payload).encode("utf-8"))
            self.send_response(status)
            self.send_header("Content-Type",
                             "text/plain" if isinstance(payload, str)
                             else "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = _reply
        do_POST = _reply

        def log_message(self, *args) -> None:
            pass

    return Handler


@pytest.fixture
def loopback():
    api = LoopbackAPI()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _handler(api))
    api.port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield api
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(autouse=True)
def _auth(monkeypatch):
    monkeypatch.setenv(AUTH_VAR, AUTH_VALUE)


@pytest.fixture
def cli_home(tmp_path, monkeypatch):
    """Isolated operator home; sentinel tokens exist only in the environment."""
    home = tmp_path / "home"
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.setenv("MINI_ORK_ROOT", str(REPO))
    monkeypatch.delenv("MINI_ORK_RUN_DIR", raising=False)
    monkeypatch.setenv("DIFY_KEY", "kb-dify-sentinel-9f1")
    monkeypatch.setenv("RAGFLOW_KEY", "kb-ragflow-sentinel-3e8")
    monkeypatch.setenv(
        "PATH",
        str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", ""),
    )
    return home


# ── in-process stdio session ─────────────────────────────────────────────────


def server_replies(monkeypatch, argv, calls):
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    ] + list(calls)
    out = io.StringIO()
    monkeypatch.setattr(
        sys, "stdin",
        io.StringIO("".join(json.dumps(r) + "\n" for r in requests)),
    )
    monkeypatch.setattr(sys, "stdout", out)
    code = openapi_mcp.main(argv)
    replies = {}
    for line in out.getvalue().splitlines():
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        if isinstance(message, dict) and "id" in message:
            replies[message["id"]] = message
    return code, replies


def rpc_call(name, arguments, request_id=3):
    return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
            "params": {"name": name, "arguments": arguments}}


def call_result(replies, call_id=3):
    assert call_id in replies, replies
    assert "error" not in replies[call_id], replies[call_id]
    return replies[call_id]["result"]


def result_text(result):
    return "\n".join(
        str(item.get("text", ""))
        for item in result.get("content") or []
        if isinstance(item, dict) and item.get("type") == "text"
    )


def dify_argv(loopback, *extra):
    return ["--spec", str(TEMPLATES / "dify-knowledge.yaml"),
            "--base-url", f"http://127.0.0.1:{loopback.port}/v1",
            "--auth-env", AUTH_VAR, *extra]


def ragflow_argv(loopback, *extra):
    return ["--spec", str(TEMPLATES / "ragflow-retrieval.yaml"),
            "--base-url", f"http://127.0.0.1:{loopback.port}",
            "--auth-env", AUTH_VAR, *extra]


def write_spec(tmp_path, document):
    path = tmp_path / "spec.yaml"
    path.write_text(json.dumps(document), encoding="utf-8")  # JSON is YAML
    return str(path)


# ── templates and the read-only flag ─────────────────────────────────────────


@pytest.mark.parametrize(
    "template,expected_name,expected_path",
    [
        ("dify-knowledge.yaml", "retrieveSegments", "/datasets/{dataset_id}/retrieve"),
        ("ragflow-retrieval.yaml", "retrieveChunks", "/api/v1/retrieval"),
    ],
)
def test_template_builds_one_read_only_tool(template, expected_name, expected_path):
    document = openapi_mcp.load_spec(TEMPLATES / template)
    assert str(document.get("openapi", "")).startswith("3.0")
    tools = openapi_mcp.build_tools(document)
    assert [tool.name for tool in tools] == [expected_name]
    tool = tools[0]
    assert tool.method == "post" and tool.path == expected_path


def test_dify_template_extensions_and_schema():
    document = openapi_mcp.load_spec(TEMPLATES / "dify-knowledge.yaml")
    path_item = next(iter(document["paths"].values()))
    operation = path_item["post"]
    assert operation["x-mini-ork-read-only"] is True
    assert operation["x-mini-ork-extract"] == {
        "items": "records",
        "text": "segment.content",
        "score": "score",
        "source": "segment.document.name",
    }
    body = operation["requestBody"]["content"]["application/json"]["schema"]
    assert "query" in body["required"]
    assert body["properties"]["query"]["maxLength"] == 250
    dataset = next(p for p in path_item["parameters"] if p["name"] == "dataset_id")
    assert dataset["in"] == "path" and dataset["required"] is True


def test_ragflow_template_extensions_and_schema():
    document = openapi_mcp.load_spec(TEMPLATES / "ragflow-retrieval.yaml")
    operation = next(iter(document["paths"].values()))["post"]
    assert operation["x-mini-ork-read-only"] is True
    assert operation["x-mini-ork-extract"] == {
        "items": "data.chunks",
        "text": "content",
        "score": "similarity",
        "source": "document_keyword",
        "error_code": "code",
    }
    body = operation["requestBody"]["content"]["application/json"]["schema"]
    assert "question" in body["required"]
    assert body["properties"]["dataset_ids"]["type"] == "array"
    assert body["properties"]["dataset_ids"]["items"]["type"] == "string"


def test_read_only_post_exposed_but_plain_post_hidden(tmp_path):
    spec = write_spec(tmp_path, {
        "openapi": "3.0.3",
        "info": {"title": "plain", "version": "1"},
        "paths": {
            "/safe": {"post": {"operationId": "safeRead",
                               "x-mini-ork-read-only": True}},
            "/write": {"post": {"operationId": "makeThing"}},
        },
    })
    document = openapi_mcp.load_spec(spec)
    assert [t.name for t in openapi_mcp.build_tools(document)] == ["safeRead"]
    assert sorted(t.name for t in openapi_mcp.build_tools(document, allow_writes=True)) == [
        "makeThing", "safeRead",
    ]


# ── --param-default ──────────────────────────────────────────────────────────


def test_param_default_removes_required_and_fills_path(loopback, monkeypatch):
    code, replies = server_replies(
        monkeypatch,
        dify_argv(loopback, "--param-default", "dataset_id=ds-default-1"),
        [rpc_call("retrieveSegments", {"query": "pricing"})],
    )
    assert code == 0
    required = replies[2]["result"]["tools"][0]["inputSchema"].get("required", [])
    assert "dataset_id" not in required and "query" in required
    assert not call_result(replies).get("isError")
    assert [r["path"] for r in loopback.requests] == [
        "/v1/datasets/ds-default-1/retrieve"
    ]

    _, bare = server_replies(monkeypatch, dify_argv(loopback), [])
    assert "dataset_id" in bare[2]["result"]["tools"][0]["inputSchema"]["required"]


def test_caller_value_overrides_param_default(loopback, monkeypatch):
    code, replies = server_replies(
        monkeypatch,
        dify_argv(loopback, "--param-default", "dataset_id=ds-default-1"),
        [rpc_call("retrieveSegments",
                  {"query": "pricing", "dataset_id": "ds-caller-2"})],
    )
    assert code == 0
    assert not call_result(replies).get("isError")
    assert [r["path"] for r in loopback.requests] == [
        "/v1/datasets/ds-caller-2/retrieve"
    ]


def test_param_default_splits_array_body_field(loopback, monkeypatch):
    loopback.default = (200, RAGFLOW_CHUNKS)
    code, replies = server_replies(
        monkeypatch,
        ragflow_argv(loopback, "--param-default", "dataset_ids=alpha,beta"),
        [rpc_call("retrieveChunks", {"question": "refunds"})],
    )
    assert code == 0
    assert not call_result(replies).get("isError")
    hit = loopback.requests[0]
    assert hit["body"]["question"] == "refunds"
    assert hit["body"]["dataset_ids"] == ["alpha", "beta"]


# ── extraction ──────────────────────────────────────────────────────────────


def test_dify_extraction_renders_numbered_list(loopback, monkeypatch):
    code, replies = server_replies(
        monkeypatch,
        dify_argv(loopback, "--param-default", "dataset_id=ds-1"),
        [rpc_call("retrieveSegments", {"query": "pricing"})],
    )
    assert code == 0
    text = result_text(call_result(replies))
    for expected in ("[1]", "[2]", "0.92", "0.71", "guide.txt", "faq.md",
                     "Pricing is per seat.", "See the FAQ for volume deals."):
        assert expected in text, text
    assert "[3]" not in text


def test_extraction_truncates_long_text(loopback, monkeypatch):
    long_text = "L" * 2000
    loopback.default = (200, {"records": [
        {"score": 0.5, "segment": {"content": long_text,
                                   "document": {"name": "big.txt"}}},
    ]})
    code, replies = server_replies(
        monkeypatch,
        dify_argv(loopback, "--param-default", "dataset_id=ds-1"),
        [rpc_call("retrieveSegments", {"query": "pricing"})],
    )
    assert code == 0
    text = result_text(call_result(replies))
    assert long_text[:1500] in text
    assert long_text[:1501] not in text


def test_extraction_caps_at_twenty_items(loopback, monkeypatch):
    loopback.default = (200, {"code": 0, "data": {"chunks": [
        {"content": f"chunk {i} says quark", "similarity": 0.5,
         "document_keyword": f"doc{i}.md", "document_id": f"d{i}"}
        for i in range(1, 26)
    ]}})
    code, replies = server_replies(
        monkeypatch,
        ragflow_argv(loopback, "--param-default", "dataset_ids=alpha"),
        [rpc_call("retrieveChunks", {"question": "quark"})],
    )
    assert code == 0
    text = result_text(call_result(replies))
    assert "[1]" in text and "[20]" in text
    assert "[21]" not in text


def test_ragflow_error_code_is_error(loopback, monkeypatch):
    loopback.default = (200, {"code": 102, "message": "You do not have permission"})
    code, replies = server_replies(
        monkeypatch,
        ragflow_argv(loopback, "--param-default", "dataset_ids=alpha"),
        [rpc_call("retrieveChunks", {"question": "refunds"})],
    )
    assert code == 0
    result = call_result(replies)
    assert result.get("isError") is True
    text = result_text(result)
    assert "102" in text and "permission" in text


def test_extract_mismatch_returns_raw_json_and_note(loopback, monkeypatch):
    payload = {"unexpected": {"shape": True}}
    loopback.default = (200, payload)
    code, replies = server_replies(
        monkeypatch,
        dify_argv(loopback),
        [rpc_call("retrieveSegments",
                  {"query": "pricing", "dataset_id": "ds-1"})],
    )
    assert code == 0
    result = call_result(replies)
    assert not result.get("isError")
    text = result_text(result)
    assert '"unexpected"' in text
    assert text.strip() != json.dumps(payload, indent=2).strip()


def test_float_zero_error_code_is_success(loopback, monkeypatch):
    loopback.default = (200, {"code": 0.0, "data": {"chunks": [{"content": "ok"}]}})
    code, replies = server_replies(
        monkeypatch,
        ragflow_argv(loopback, "--param-default", "dataset_ids=alpha"),
        [rpc_call("retrieveChunks", {"question": "refunds"})],
    )
    assert code == 0
    result = call_result(replies)
    assert not result.get("isError")
    assert "ok" in result_text(result)


def test_null_error_code_is_error(loopback, monkeypatch):
    loopback.default = (200, {"code": None, "data": {"chunks": [{"content": "ok"}]}})
    code, replies = server_replies(
        monkeypatch,
        ragflow_argv(loopback, "--param-default", "dataset_ids=alpha"),
        [rpc_call("retrieveChunks", {"question": "refunds"})],
    )
    assert code == 0
    assert call_result(replies).get("isError") is True


def test_extracting_get_sends_no_body(loopback, monkeypatch, tmp_path):
    spec = write_spec(tmp_path, {
        "openapi": "3.0.3",
        "info": {"title": "search", "version": "1"},
        "paths": {
            "/search": {
                "get": {
                    "operationId": "searchDocs",
                    "parameters": [
                        {"name": "q", "in": "query", "required": True,
                         "schema": {"type": "string"}},
                    ],
                    "x-mini-ork-extract": {"items": "hits", "text": "snippet"},
                },
            },
        },
    })
    loopback.default = (200, {"hits": [{"snippet": "hello"}]})
    code, replies = server_replies(
        monkeypatch,
        ["--spec", spec, "--base-url", f"http://127.0.0.1:{loopback.port}"],
        [rpc_call("searchDocs", {"q": "pricing", "stray": "ignored"})],
    )
    assert code == 0
    result = call_result(replies)
    assert "hello" in result_text(result)
    hit = loopback.requests[-1]
    assert hit["method"] == "GET"
    assert hit["body"] is None


def test_non_json_response_with_extract_does_not_crash(loopback, monkeypatch):
    loopback.default = (200, "not json at all")
    code, replies = server_replies(
        monkeypatch,
        dify_argv(loopback),
        [rpc_call("retrieveSegments",
                  {"query": "pricing", "dataset_id": "ds-1"})],
    )
    assert code == 0
    result = call_result(replies)
    assert not result.get("isError")
    assert "not json at all" in result_text(result)


# ── mini-ork mcp add-kb, end to end ─────────────────────────────────────────


def _registry(home: Path) -> dict:
    path = home / "config" / "mcp_servers.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8")).get("mcpServers", {})


def test_add_kb_dify_end_to_end(cli_home, loopback, capsys):
    loopback.default = (200, DIFY_RECORDS)
    rc = mcp_cmd.main([
        "add-kb", "kb", "--template", "dify",
        "--base-url", f"http://127.0.0.1:{loopback.port}/v1",
        "--auth-env", "DIFY_KEY", "--dataset", DIFY_DATASET,
    ])
    assert rc == 0, capsys.readouterr().err

    spec_copy = cli_home / "config" / "mcp-specs" / "kb.yaml"
    assert spec_copy.is_file()
    openapi_mcp.load_spec(spec_copy)

    entry = _registry(cli_home)["kb"]
    entry_text = json.dumps(entry)
    assert "${DIFY_KEY}" in entry_text
    assert "kb-dify-sentinel-9f1" not in entry_text
    args = [str(part) for part in entry["args"]]
    assert args[:2] == ["-m", "mini_ork.dispatch.openapi_mcp"]
    assert f"http://127.0.0.1:{loopback.port}/v1" in args
    assert "dataset_id=" + DIFY_DATASET in args
    assert entry["env"]["DIFY_KEY"] == "${DIFY_KEY}"

    capsys.readouterr()
    rc = mcp_cmd.main([
        "test", "kb", "--tool", "retrieveSegments",
        "--args", '{"query": "pricing"}',
    ])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "[1]" in out and "0.92" in out and "guide.txt" in out

    hit = loopback.requests[-1]
    assert hit["method"] == "POST"
    assert hit["authorization"] == "Bearer kb-dify-sentinel-9f1"
    assert hit["path"] == f"/v1/datasets/{DIFY_DATASET}/retrieve"
    assert hit["body"]["query"] == "pricing"


def test_add_kb_ragflow_end_to_end(cli_home, loopback, capsys):
    loopback.default = (200, RAGFLOW_CHUNKS)
    rc = mcp_cmd.main([
        "add-kb", "kbrag", "--template", "ragflow",
        "--base-url", f"http://127.0.0.1:{loopback.port}",
        "--auth-env", "RAGFLOW_KEY",
        "--dataset", "ds-alpha", "--dataset", "ds-beta",
    ])
    assert rc == 0, capsys.readouterr().err
    args = [str(part) for part in _registry(cli_home)["kbrag"]["args"]]
    assert "dataset_ids=ds-alpha,ds-beta" in args

    capsys.readouterr()
    rc = mcp_cmd.main([
        "test", "kbrag", "--tool", "retrieveChunks",
        "--args", '{"question": "refunds"}',
    ])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "[1]" in out and "0.87" in out and "handbook.md" in out

    hit = loopback.requests[-1]
    assert hit["authorization"] == "Bearer kb-ragflow-sentinel-3e8"
    assert hit["path"] == "/api/v1/retrieval"
    assert hit["body"]["dataset_ids"] == ["ds-alpha", "ds-beta"]


def test_add_kb_error_result_exits_1_with_json(cli_home, loopback, capsys):
    assert mcp_cmd.main([
        "add-kb", "kbrag", "--template", "ragflow",
        "--base-url", f"http://127.0.0.1:{loopback.port}",
        "--auth-env", "RAGFLOW_KEY", "--dataset", "ds-alpha",
    ]) == 0
    loopback.queue = [(200, {"code": 102, "message": "bad key"})]
    capsys.readouterr()
    rc = mcp_cmd.main([
        "test", "kbrag", "--tool", "retrieveChunks",
        "--args", '{"question": "refunds"}', "--json",
    ])
    assert rc == 1, capsys.readouterr().out


def test_add_kb_refuses_existing_and_unknown_template(cli_home, loopback, capsys):
    argv = [
        "add-kb", "kb", "--template", "dify",
        "--base-url", f"http://127.0.0.1:{loopback.port}/v1",
        "--auth-env", "DIFY_KEY", "--dataset", DIFY_DATASET,
    ]
    assert mcp_cmd.main(argv) == 0
    capsys.readouterr()
    assert mcp_cmd.main(argv) != 0
    assert mcp_cmd.main([*argv, "--replace"]) == 0

    capsys.readouterr()
    assert mcp_cmd.main([
        "add-kb", "other", "--template", "notion",
        "--base-url", f"http://127.0.0.1:{loopback.port}/v1",
        "--auth-env", "DIFY_KEY",
    ]) != 0
    assert not (cli_home / "config" / "mcp-specs" / "other.yaml").exists()
    assert "other" not in _registry(cli_home)


def test_add_kb_prints_tool_next_command_and_grant(cli_home, loopback, capsys):
    rc = mcp_cmd.main([
        "add-kb", "kb", "--template", "dify",
        "--base-url", f"http://127.0.0.1:{loopback.port}/v1",
        "--auth-env", "DIFY_KEY", "--dataset", DIFY_DATASET,
    ])
    out = capsys.readouterr().out
    assert rc == 0
    assert "retrieveSegments" in out
    assert "mcp test" in out
    assert "mcp_servers: [kb]" in out


def test_no_secret_value_reaches_spec_registry_or_output(cli_home, loopback, capsys):
    rc = mcp_cmd.main([
        "add-kb", "kb", "--template", "dify",
        "--base-url", f"http://127.0.0.1:{loopback.port}/v1",
        "--auth-env", "DIFY_KEY", "--dataset", DIFY_DATASET,
    ])
    captured = capsys.readouterr()
    assert rc == 0
    registry = (cli_home / "config" / "mcp_servers.json").read_text(encoding="utf-8")
    spec = (cli_home / "config" / "mcp-specs" / "kb.yaml").read_text(encoding="utf-8")
    for surface in (registry, spec, captured.out, captured.err):
        assert "kb-dify-sentinel-9f1" not in surface
    assert "${DIFY_KEY}" in registry


def test_usage_documents_add_kb():
    assert "add-kb" in mcp_cmd._USAGE
    # The continuation must wrap, not fold into one line via a trailing `\`.
    assert "--base-url <url>\n      --auth-env NAME" in mcp_cmd._USAGE


def test_add_kb_rejects_path_in_server_name(cli_home, loopback, capsys):
    rc = mcp_cmd.main([
        "add-kb", "../escape", "--template", "dify",
        "--base-url", f"http://127.0.0.1:{loopback.port}/v1",
        "--auth-env", "DIFY_KEY", "--dataset", DIFY_DATASET,
    ])
    assert rc != 0, capsys.readouterr().out
    assert not (cli_home / "config" / "escape.yaml").exists()
    assert not (cli_home / "config" / "mcp-specs" / "../escape.yaml").exists()
    assert "../escape" not in _registry(cli_home)


def test_add_kb_write_failure_leaves_no_orphan_spec(cli_home, loopback, monkeypatch, capsys):
    def boom(name, entry, env=None):
        raise mcp_cmd.McpRegistryError("disk full")

    monkeypatch.setattr(mcp_cmd, "write_entry", boom)
    rc = mcp_cmd.main([
        "add-kb", "kb", "--template", "dify",
        "--base-url", f"http://127.0.0.1:{loopback.port}/v1",
        "--auth-env", "DIFY_KEY", "--dataset", DIFY_DATASET,
    ])
    assert rc != 0, capsys.readouterr().out
    specs_dir = cli_home / "config" / "mcp-specs"
    assert not (specs_dir / "kb.yaml").exists()
    assert not list(specs_dir.glob("*.tmp"))


def test_import_openapi_accepts_param_default(cli_home, tmp_path, capsys):
    spec = write_spec(tmp_path, {
        "openapi": "3.0.3",
        "info": {"title": "docs", "version": "1"},
        "paths": {
            "/search": {
                "get": {
                    "operationId": "searchDocs",
                    "parameters": [
                        {"name": "collection", "in": "query", "required": True,
                         "schema": {"type": "string"}},
                    ],
                },
            },
        },
    })
    rc = mcp_cmd.main([
        "import-openapi", "docs",
        "--spec", spec,
        "--base-url", "https://docs.example.com",
        "--auth-env", "DOCS_TOKEN",
        "--param-default", "collection=handbook",
    ])
    assert rc == 0, capsys.readouterr().err
    args = [str(part) for part in _registry(cli_home)["docs"]["args"]]
    assert "--param-default" in args
    assert "collection=handbook" in args


def test_operator_docs_cover_kb_connectors():
    text = (REPO / "docs" / "operator" / "kb-connectors.md").read_text(encoding="utf-8").lower()
    for term in ("dify", "ragflow", "add-kb", "mcp test", "mcp_servers", "vault"):
        assert term in text, term
