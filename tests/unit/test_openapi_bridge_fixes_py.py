"""Regression tests for the three openapi_mcp merge-time faults.

Covers the kickoff's Done When list:

1. ``x-mini-ork-read-only`` is honoured on ``POST`` only; on any other write
   verb it is ignored and logged, exactly like an unflagged write.
2. A recursive YAML alias (list or mapping) is refused by ``load_spec`` with an
   ``OpenApiError`` naming the offending dotted path.
3. A shared anchor reached twice without a cycle still loads and builds.
4. A self-referential dict built in code makes ``build_tools`` raise
   ``OpenApiError``, never ``RecursionError``.
5. Malformed path-level ``parameters`` skip every operation under that path
   (one stderr line each) while other paths still serve.
6. The RAGFlow template's flagged ``POST`` read stays exposed without
   ``--allow-writes``.

Everything is hermetic: no network, no ``sys.modules``/``sys.path`` edits.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from mini_ork.dispatch.openapi_mcp import OpenApiError, build_tools, load_spec

REPO_ROOT = Path(__file__).resolve().parents[2]
RAGFLOW_TEMPLATE = REPO_ROOT / "config" / "mcp-templates" / "ragflow-retrieval.yaml"

IGNORE_LINE = "[openapi-mcp] ignoring x-mini-ork-read-only"
SKIP_LINE = "[openapi-mcp] skipping operation"


def _write_spec(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _flagged(operation_id: str) -> dict:
    return {
        "operationId": operation_id,
        "x-mini-ork-read-only": True,
        "responses": {},
    }


# ── 1. the read-only flag applies to POST only ───────────────────────────────


def test_read_only_flag_post_only(capsys):
    """Flagged POST is exposed; the same flag on other verbs is ignored + logged."""
    spec = {
        "openapi": "3.0.0",
        "info": {"title": "flagged-writes", "version": "1"},
        "paths": {
            "/items": {
                "post": _flagged("post_items"),
                "put": _flagged("put_items"),
                "patch": _flagged("patch_items"),
                "delete": _flagged("delete_items"),
                "options": _flagged("options_items"),
                "trace": _flagged("trace_items"),
            }
        },
    }

    without_writes = build_tools(spec)
    assert {tool.method: tool.name for tool in without_writes} == {"post": "post_items"}

    err = capsys.readouterr().err
    ignore_lines = [line for line in err.splitlines() if IGNORE_LINE in line]
    assert len(ignore_lines) == 5, ignore_lines
    for method in ("PUT", "PATCH", "DELETE", "OPTIONS", "TRACE"):
        assert f"{IGNORE_LINE} on {method} /items" in err
    assert "only POST may be marked read-only" in err

    with_writes = build_tools(spec, allow_writes=True)
    assert {tool.method for tool in with_writes} == {
        "post", "put", "patch", "delete", "options", "trace",
    }
    assert IGNORE_LINE not in capsys.readouterr().err


def test_read_only_flag_ignored_before_include_filter(capsys):
    """The ignore line is logged before include filtering drops the operation."""
    spec = {
        "openapi": "3.0.0",
        "info": {"title": "flagged-include", "version": "1"},
        "paths": {
            "/items": {
                "get": {"operationId": "get_items", "responses": {}},
                "delete": _flagged("delete_items"),
            }
        },
    }

    tools = build_tools(spec, include="get_items")

    assert [tool.method for tool in tools] == ["get"]
    err = capsys.readouterr().err
    assert f"{IGNORE_LINE} on DELETE /items" in err


# ── 2./3. recursive YAML aliases refused; shared aliases still valid ─────────


def test_recursive_alias_list_cycle_refused(tmp_path):
    """``x: &a [*a]`` is refused at load, naming the dotted path."""
    spec_file = _write_spec(
        tmp_path,
        "list-cycle.yaml",
        """\
openapi: "3.0.0"
info:
  title: list-cycle
  version: "1"
paths: {}
x: &a [*a]
""",
    )

    with pytest.raises(OpenApiError) as excinfo:
        load_spec(spec_file)

    message = str(excinfo.value)
    assert "contains a recursive YAML alias at" in message
    assert "list-cycle.yaml" in message
    assert re.search(r"at:?\s+x\b", message), message


def test_recursive_alias_mapping_cycle_refused(tmp_path):
    """A mapping anchor that contains itself is refused at load."""
    spec_file = _write_spec(
        tmp_path,
        "mapping-cycle.yaml",
        """\
openapi: "3.0.0"
info:
  title: mapping-cycle
  version: "1"
paths: {}
x-map: &m
  child: *m
""",
    )

    with pytest.raises(OpenApiError) as excinfo:
        load_spec(spec_file)

    message = str(excinfo.value)
    assert "contains a recursive YAML alias at" in message
    assert "mapping-cycle.yaml" in message
    assert re.search(r"at:?\s+x-map\b", message), message


def test_shared_alias_without_cycle_still_builds(tmp_path):
    """Reusing one anchor twice is not a cycle: the spec still loads and builds."""
    spec_file = _write_spec(
        tmp_path,
        "shared-alias.yaml",
        """\
openapi: "3.0.0"
info:
  title: shared-alias
  version: "1"

page_schema: &page
  type: integer

x-reuse: *page

paths:
  /a:
    get:
      operationId: a_get
      parameters:
        - name: page
          in: query
          schema: *page
  /b:
    get:
      operationId: b_get
      parameters:
        - name: page
          in: query
          schema: *page
""",
    )

    spec = load_spec(spec_file)  # must not raise
    tools = build_tools(spec)

    assert {tool.name for tool in tools} == {"a_get", "b_get"}
    for tool in tools:
        assert "page" in tool.input_schema["properties"]


# ── 4. an in-code self-referential dict becomes OpenApiError ─────────────────


def test_build_tools_wraps_recursion_error():
    """A cycle built in Python raises OpenApiError, never a bare RecursionError."""
    schema: dict = {"type": "object", "properties": {}}
    schema["properties"]["child"] = schema
    spec = {
        "openapi": "3.0.0",
        "info": {"title": "in-code-cycle", "version": "1"},
        "paths": {
            "/loop": {
                "get": {
                    "operationId": "loop_get",
                    "parameters": [
                        {"name": "q", "in": "query", "schema": schema}
                    ],
                }
            }
        },
    }

    with pytest.raises(OpenApiError) as excinfo:
        build_tools(spec)

    assert "recursive" in str(excinfo.value)


# ── 5. path-level parameters validated like operation-level ones ─────────────


def _path_level_spec(bad_parameters):
    return {
        "openapi": "3.0.0",
        "info": {"title": "path-parameters", "version": "1"},
        "paths": {
            "/bad": {
                "parameters": bad_parameters,
                "get": {"responses": {}},
                "head": {"responses": {}},
            },
            "/good": {
                "get": {"operationId": "good_get", "responses": {}},
            },
        },
    }


def _skip_lines(err: str) -> list[str]:
    return [line for line in err.splitlines() if SKIP_LINE in line]


def test_path_level_parameters_non_list_skipped(capsys):
    """``parameters: 5`` skips every operation under the path, one line each."""
    tools = build_tools(_path_level_spec(5))

    assert [tool.name for tool in tools] == ["good_get"]

    err = capsys.readouterr().err
    assert len(_skip_lines(err)) == 2, _skip_lines(err)
    assert "GET /bad" in err
    assert "HEAD /bad" in err
    assert "parameters must be a list" in err


def test_path_level_parameters_non_object_entry_skipped(capsys):
    """``parameters: [7]`` skips every operation under the path, one line each."""
    tools = build_tools(_path_level_spec([7]))

    assert [tool.name for tool in tools] == ["good_get"]

    err = capsys.readouterr().err
    assert len(_skip_lines(err)) == 2, _skip_lines(err)
    assert "GET /bad" in err
    assert "HEAD /bad" in err
    assert "parameters[0] must be an object" in err


# ── 6. the RAGFlow template's flagged POST read stays exposed ────────────────


def test_ragflow_post_read_still_exposed():
    """The shipped template's read-only POST builds without allow_writes."""
    spec = load_spec(RAGFLOW_TEMPLATE)
    tools = build_tools(spec)

    by_name = {tool.name: tool for tool in tools}
    assert set(by_name) == {"retrieveChunks"}
    tool = by_name["retrieveChunks"]
    assert tool.method == "post"
    assert tool.path == "/api/v1/retrieval"
