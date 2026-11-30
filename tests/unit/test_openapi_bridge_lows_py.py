"""Regression tests for the four OpenAPI→MCP bridge low findings.

Kickoff: "OpenAPI→MCP bridge: deep nesting, host-less base URLs, unknown param
defaults, doc drift". Covers the kickoff's Done When list:

1. A deeply nested (but acyclic) spec makes ``load_spec`` raise ``OpenApiError``
   containing ``nested too deeply``; no ``RecursionError`` escapes, and a
   moderately nested spec still parses.
2. ``validate_base_url`` requires a non-empty host for both ``http`` and
   ``https``, names only the scheme on failure, and accepts real hosts.
3. On the shipped ``config/mcp-templates/ragflow-retrieval.yaml`` tool
   ``retrieveChunks``, an unknown ``--param-default`` is dropped and logged
   once; a matching default is kept and still reaches the request body.
4. ``docs/operator/kb-connectors.md`` states the ``POST``-only rule and records
   the refusal, and no longer claims the flag exposes any operation.

Everything is hermetic: a temp spec file and a loopback HTTP server, no network
and no credentials.
"""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from mini_ork.dispatch.openapi_mcp import (
    OpenApiError,
    build_tools,
    call_tool,
    load_spec,
    parse_param_defaults,
    validate_base_url,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DOC_PATH = REPO_ROOT / "docs" / "operator" / "kb-connectors.md"
RAGFLOW_TEMPLATE = REPO_ROOT / "config" / "mcp-templates" / "ragflow-retrieval.yaml"


# ── spec fixtures ────────────────────────────────────────────────────────────


def _deep_nested_spec_text(depth: int) -> str:
    """A valid OpenAPI document carrying ``depth`` nested flow lists."""
    return (
        "openapi: 3.0.0\n"
        "info:\n"
        "  title: deep\n"
        "  version: '1'\n"
        "paths: {}\n"
        "deep: " + "[" * depth + "]" * depth + "\n"
    )


def _ragflow_tools(param_defaults):
    """Build tools from the shipped RAGFlow template — the real operator path."""
    return build_tools(
        load_spec(RAGFLOW_TEMPLATE),
        param_defaults=param_defaults,
    )


@pytest.fixture
def request_capture():
    """A loopback HTTP server that records the outgoing request."""
    captured: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def _record_and_reply(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            captured.append(
                {
                    "method": self.command,
                    "path": self.path,
                    "body": raw.decode("utf-8", "replace"),
                }
            )
            payload = b'{"data": {"chunks": []}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_POST = _record_and_reply
        do_GET = _record_and_reply

        def log_message(self, *args):  # silence the default stderr access log
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield {
            "requests": captured,
            "base_url": "http://127.0.0.1:%d" % server.server_address[1],
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# ── 1. deep nesting becomes OpenApiError ─────────────────────────────────────


def test_load_spec_reports_deep_nesting_as_openapi_error(tmp_path):
    spec_file = tmp_path / "deep.yaml"
    spec_file.write_text(_deep_nested_spec_text(2000), encoding="utf-8")

    with pytest.raises(OpenApiError) as excinfo:
        load_spec(spec_file)

    message = str(excinfo.value)
    assert "nested too deeply" in message.lower(), message


def test_load_spec_still_accepts_a_moderately_nested_spec(tmp_path):
    spec_file = tmp_path / "shallow.yaml"
    spec_file.write_text(_deep_nested_spec_text(50), encoding="utf-8")

    document = load_spec(spec_file)

    assert isinstance(document, dict)
    assert document["openapi"] == "3.0.0"


# ── 2. host-less base URLs are refused ───────────────────────────────────────


@pytest.mark.parametrize(
    "base_url",
    ["https://", "https:///v1", "https://:443", "http://"],
)
def test_validate_base_url_rejects_hostless_urls(base_url):
    with pytest.raises(OpenApiError):
        validate_base_url(base_url)


@pytest.mark.parametrize(
    "base_url",
    ["https://api.example.com/v1", "http://127.0.0.1:8080"],
)
def test_validate_base_url_accepts_urls_with_a_host(base_url):
    assert validate_base_url(base_url) is None


def test_validate_base_url_rejects_hostless_http_even_when_http_is_allowed():
    with pytest.raises(OpenApiError):
        validate_base_url("http://", allow_insecure_http=True)

    # The knob keeps its one job: a non-loopback plain-http host is allowed.
    assert validate_base_url("http://api.example.com", allow_insecure_http=True) is None


def test_validate_base_url_error_names_the_scheme_without_echoing_the_url():
    base_url = "https://alice:s3cr3t@"

    with pytest.raises(OpenApiError) as excinfo:
        validate_base_url(base_url)

    message = str(excinfo.value)
    assert "https" in message.lower(), message
    assert base_url not in message, message
    assert "s3cr3t" not in message, message
    assert "alice" not in message, message


def test_validate_base_url_still_rejects_plain_http_for_non_loopback():
    with pytest.raises(OpenApiError):
        validate_base_url("http://api.example.com")


# ── 3. unknown --param-default is dropped and logged ────────────────────────

IGNORE_DEFAULT = "[openapi-mcp] ignoring --param-default"


def test_unknown_param_default_is_dropped_from_the_tool_and_logged(capsys):
    defaults = parse_param_defaults(["bogus_field=x", "dataset_ids=ds1,ds2"])

    tools = _ragflow_tools(defaults)

    assert [tool.name for tool in tools] == ["retrieveChunks"]
    tool = tools[0]
    assert "bogus_field" not in tool.param_defaults, tool.param_defaults
    assert tool.param_defaults.get("dataset_ids") == ["ds1", "ds2"], tool.param_defaults

    stderr = capsys.readouterr().err
    assert IGNORE_DEFAULT in stderr, stderr
    assert "ignoring --param-default bogus_field for retrieveChunks" in stderr, stderr
    assert "no such parameter or body field" in stderr, stderr


def test_matching_param_default_is_kept_and_reaches_the_request_body(
    request_capture,
):
    defaults = parse_param_defaults(["bogus_field=x", "dataset_ids=ds1,ds2"])

    tools = _ragflow_tools(defaults)
    assert [tool.name for tool in tools] == ["retrieveChunks"]
    tool = tools[0]
    assert tool.param_defaults.get("dataset_ids") == ["ds1", "ds2"], tool.param_defaults

    result = call_tool(
        tool,
        {"question": "hello"},
        request_capture["base_url"],
        {},
    )

    assert result["isError"] is False, result
    assert len(request_capture["requests"]) == 1, request_capture["requests"]
    sent = request_capture["requests"][0]
    assert sent["path"] == "/api/v1/retrieval", sent
    body = json.loads(sent["body"])
    assert "bogus_field" not in body, body
    assert body.get("dataset_ids") == ["ds1", "ds2"], body
    assert body.get("question") == "hello", body


def test_dropped_param_default_is_logged_exactly_once(capsys):
    defaults = parse_param_defaults(["bogus_field=x", "dataset_ids=ds1,ds2"])

    _ragflow_tools(defaults)

    stderr = capsys.readouterr().err
    mentioning = [line for line in stderr.splitlines() if "bogus_field" in line]
    assert len(mentioning) == 1, stderr
    assert "dataset_ids" not in mentioning[0], mentioning[0]
    assert not re.search(r"--param-default\s+dataset_ids\b", stderr), stderr


def test_param_default_matching_a_body_field_is_kept(capsys):
    defaults = parse_param_defaults(["question=from-default"])

    tools = _ragflow_tools(defaults)

    tool = tools[0]
    assert tool.param_defaults.get("question") == "from-default", tool.param_defaults
    assert "ignoring --param-default question" not in capsys.readouterr().err


# ── 4. the doc states the POST-only read-only rule ──────────────────────────


def _read_only_bullet() -> str:
    """The bullet that documents ``x-mini-ork-read-only`` and ``--allow-writes``."""
    lines = DOC_PATH.read_text(encoding="utf-8").splitlines()
    chosen = next(
        index
        for index, line in enumerate(lines)
        if "x-mini-ork-read-only" in line
        and "--allow-writes" in line
        and not line.strip().startswith("```")
    )
    block = [lines[chosen]]
    for line in lines[chosen + 1 :]:
        if not line.strip() or line.startswith("- "):
            break
        block.append(line)
    return "\n".join(block)


def test_read_only_description_mentions_post():
    assert re.search(r"\bpost\b", _read_only_bullet(), re.IGNORECASE)


def test_read_only_description_no_longer_claims_the_flag_exposes_any_operation():
    assert re.search(r"exposes the operation", DOC_PATH.read_text(encoding="utf-8"), re.IGNORECASE) is None


def test_read_only_description_states_the_refusal_is_recorded():
    block = _read_only_bullet()
    assert re.search(r"ignor|post only|only post", block, re.IGNORECASE), block
    assert re.search(r"stderr|log|warn|refus", block, re.IGNORECASE), block
