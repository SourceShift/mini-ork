"""An MCP stdio server that exposes an OpenAPI 3.x document's operations as tools.

A company's internal REST APIs are not MCP servers, so without this bridge
someone has to write a wrapper before a mini-ork node can reach one. This module
turns a plain OpenAPI document into the MCP surface a node already understands:

    python -m mini_ork.dispatch.openapi_mcp --spec api.yaml \\
        --base-url https://api.example.com [--auth-env TOKEN] \\
        [--header-env X-Tenant=TENANT] [--allow-writes] [--include opId,...] \\
        [--param-default NAME=VALUE]

JSON-RPC 2.0 runs over stdin/stdout, one object per line. Every diagnostic goes
to stderr: stdout is the MCP transport, so a stray ``print`` there corrupts the
stream.

Safety properties, and why they exist:

- Only ``GET``/``HEAD`` are exposed unless ``--allow-writes`` is given, so an
  agent granted this server cannot mutate the API by accident. A ``POST``
  operation that declares ``x-mini-ork-read-only: true`` is the exception: it
  is a documented read (a search POST, for instance) and is exposed without
  ``--allow-writes``. The flag is honoured on ``POST`` alone — on every other
  write verb it is ignored, so a spec cannot smuggle a ``DELETE`` or ``PUT``
  into the read-only set, and one stderr line records the refusal.
- A recursive YAML alias (``a: &x [*x]``, or a mapping containing itself) is
  refused at load time with ``OpenApiError`` rather than surfacing later as a
  ``RecursionError`` somewhere deeper in the builder.
- ``--auth-env``/``--header-env`` fail closed: an unset variable stops startup
  with exit 2 rather than sending an empty ``Authorization`` header.
- A plain ``http`` base URL is refused for anything but loopback unless
  ``--allow-insecure-http`` is passed, so a misconfiguration cannot ship a
  bearer token over the wire in the clear.
- Redirects are not followed (a 3xx is a response, not a next request), the
  response is capped at 1 MiB, and requests time out after 30 s.

The builder (``build_tools``) is shared with ``mini-ork mcp import-openapi`` so a
spec is validated by exactly the code that will serve it.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml

_PROTOCOL_VERSION = "2024-11-05"
_MAX_REF_DEPTH = 10
_RESPONSE_CAP = 1024 * 1024
_REQUEST_TIMEOUT = 30
_EXTRACT_MAX_ITEMS = 20
_EXTRACT_MAX_TEXT = 1500

_MISSING = object()

_READ_METHODS = frozenset({"get", "head"})
_WRITE_METHODS = frozenset({"post", "put", "patch", "delete", "options", "trace"})
_METHOD_ORDER = ("get", "head", "post", "put", "patch", "delete", "options", "trace")
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_DISALLOWED_NAME_CHARS = re.compile(r"[^a-zA-Z0-9_-]")


class OpenApiError(ValueError):
    """The spec or this server's configuration cannot produce a usable server."""


class RemoteRefError(OpenApiError):
    """An operation's schema references a document outside this spec file."""


@dataclass(frozen=True)
class Tool:
    """One OpenAPI operation, in the shape MCP reads and the shape a call needs."""

    name: str
    method: str
    path: str
    description: str
    input_schema: dict[str, Any]
    parameters: tuple[dict[str, Any], ...]
    body_required: bool
    body_schema: dict[str, Any] | None = None
    param_defaults: dict[str, Any] = field(default_factory=dict)
    # Names in ``param_defaults`` that fill a request-body field rather than a
    # declared parameter; ``call_tool`` injects exactly these into the body.
    body_default_names: frozenset[str] = frozenset()
    extract: dict[str, str] | None = None
    flatten_body: bool = False

    def as_mcp(self) -> dict[str, Any]:
        """The public ``tools/list`` entry — name, description and inputSchema."""
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }


# ── spec loading and $ref resolution ─────────────────────────────────────────


def load_spec(path: str | Path) -> dict[str, Any]:
    """Parse an OpenAPI 3.x document, raising ``OpenApiError`` on anything else."""
    target = Path(path)
    try:
        text = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise OpenApiError(f"cannot read spec {target}: {exc}") from exc
    try:
        document = yaml.safe_load(text)
    except RecursionError as exc:
        # PyYAML recurses while constructing nested flow collections, so a
        # deeply nested (but acyclic) document escapes its own error type and
        # surfaces here as a bare interpreter fault. Present it like any other
        # unparseable spec instead of letting the server die with a traceback.
        raise OpenApiError(f"spec {target} is nested too deeply to parse") from exc
    except yaml.YAMLError as exc:
        raise OpenApiError(f"cannot parse spec {target}: {exc}") from exc
    if not isinstance(document, dict):
        raise OpenApiError(f"spec {target} is not an OpenAPI document")
    version = document.get("openapi")
    if not isinstance(version, str) or not version.startswith("3."):
        raise OpenApiError(f"spec {target} is not an OpenAPI 3.x document")
    _reject_recursive_aliases(document, target)
    return document


def _reject_recursive_aliases(document: dict[str, Any], target: Path) -> None:
    """Refuse a document whose YAML anchors make a container contain itself.

    ``yaml.safe_load`` materialises ``a: &x [*x]`` as a self-referential Python
    object, so the builder — and anything that walks or serialises the spec —
    would die with ``RecursionError`` long after the parse. The walk here is an
    explicit stack rather than Python recursion (a recursive check would
    reproduce the fault it guards) and identity-based: a container already on
    the current ancestry path is a cycle, while the same anchor reached twice
    from different places is merely shared and stays valid.
    """
    # (node, dotted path from the root, leaving) — the ``leaving`` markers pop
    # a node off the ancestry path once its subtree is fully explored.
    stack: list[tuple[Any, str, bool]] = [(document, "", False)]
    on_path: set[int] = set()
    explored: set[int] = set()
    while stack:
        node, dotted, leaving = stack.pop()
        if not isinstance(node, (dict, list)):
            continue
        if leaving:
            on_path.discard(id(node))
            explored.add(id(node))
            continue
        if id(node) in on_path:
            raise OpenApiError(
                f"spec {target} contains a recursive YAML alias at "
                f"{dotted or '<root>'}"
            )
        if id(node) in explored:
            continue
        on_path.add(id(node))
        stack.append((node, dotted, True))
        if isinstance(node, dict):
            entries = [(str(key), value) for key, value in node.items()]
        else:
            entries = [(str(index), value) for index, value in enumerate(node)]
        for key, value in entries:
            stack.append((value, f"{dotted}.{key}" if dotted else key, False))


def _lookup_pointer(spec: dict[str, Any], ref: str) -> Any:
    """Resolve a local JSON pointer such as ``#/components/schemas/Pet``."""
    node: Any = spec
    for raw in ref[2:].split("/"):
        token = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(node, list):
            try:
                node = node[int(token)]
            except (ValueError, IndexError) as exc:
                raise OpenApiError(f"cannot resolve $ref {ref!r}") from exc
        elif isinstance(node, dict) and token in node:
            node = node[token]
        else:
            raise OpenApiError(f"cannot resolve $ref {ref!r}")
    return node


def _resolve_refs(
    node: Any,
    spec: dict[str, Any],
    depth: int = 0,
    ref_path: frozenset[str] = frozenset(),
) -> Any:
    """Inline local ``$ref``s up to ``_MAX_REF_DEPTH`` hops; reject remote ones.

    A cyclic local schema (``Node.next -> Node``) would otherwise recurse
    forever; at the depth cap — or the moment a reference revisits one already
    on the current resolution path — the reference becomes a bare
    ``{"type": "object"}`` so the tool stays usable and no ``$ref`` reaches the
    wire. Tracking the path also bounds *breadth*: without it a self-referential
    schema with k ref'd properties fans the same references out again on every
    hop, so a heavily cross-referenced spec costs k**depth nodes.
    """
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            if depth >= _MAX_REF_DEPTH or ref in ref_path:
                return {"type": "object"}
            if not ref.startswith("#/"):
                raise RemoteRefError(f"remote $ref {ref!r} is not supported")
            resolved = _resolve_refs(
                _lookup_pointer(spec, ref), spec, depth + 1, ref_path | {ref}
            )
            if not isinstance(resolved, dict):
                return {"type": "object"}
            siblings = {
                key: _resolve_refs(value, spec, depth, ref_path | {ref})
                for key, value in node.items()
                if key != "$ref"
            }
            if siblings:
                merged = dict(resolved)
                merged.update(siblings)
                return merged
            return resolved
        return {key: _resolve_refs(value, spec, depth, ref_path) for key, value in node.items()}
    if isinstance(node, list):
        return [_resolve_refs(item, spec, depth, ref_path) for item in node]
    return node


def _resolve_object(node: Any, spec: dict[str, Any], what: str) -> Any:
    """Resolve a top-level ``$ref`` (and any chain of them) on a parameter or
    requestBody object.

    These point at ``#/components/parameters`` / ``#/components/requestBodies``,
    not schemas, so the pointer must be followed before ``name``/``in``/
    ``content`` can be read. A remote reference raises ``RemoteRefError``; the
    caller skips that one operation and logs it, keeping the rest of the spec.
    """
    seen: set[str] = set()
    while isinstance(node, dict) and isinstance(node.get("$ref"), str):
        ref = node["$ref"]
        if ref in seen:
            raise OpenApiError(f"cyclic $ref {ref!r} in {what}")
        seen.add(ref)
        if not ref.startswith("#/"):
            raise RemoteRefError(f"remote $ref {ref!r} in {what} is not supported")
        resolved = _lookup_pointer(spec, ref)
        if not isinstance(resolved, dict):
            raise OpenApiError(f"$ref {ref!r} in {what} does not resolve to an object")
        siblings = {key: value for key, value in node.items() if key != "$ref"}
        if siblings:
            merged = dict(resolved)
            merged.update(siblings)
            node = merged
        else:
            node = resolved
    return node


_OBJECT_BODY_KEYWORDS = ("properties", "allOf", "anyOf", "oneOf", "additionalProperties")


def _walk_body_properties(
    node: Any,
    spec: dict[str, Any],
    properties: dict[str, Any],
    state: dict[str, bool],
    seen_refs: frozenset[str],
    seen_nodes: set[int],
) -> None:
    """Collect merged body ``properties`` and whether the schema closes itself.

    The body schema reaching ``_build_tool`` is already ``$ref``-resolved, but a
    surviving local reference is followed here too so the answer stays right
    for a caller that hands in a raw schema. ``seen_refs`` (a reference already
    on the walk) and ``seen_nodes`` (a shared subtree already visited) make a
    recursive schema terminate; a repeated branch contributes nothing new.
    """
    if not isinstance(node, dict):
        return
    if id(node) in seen_nodes:
        return
    seen_nodes.add(id(node))
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/") and ref not in seen_refs:
        try:
            target = _lookup_pointer(spec, ref)
        except OpenApiError:
            target = None
        if target is not None:
            _walk_body_properties(
                target, spec, properties, state, seen_refs | {ref}, seen_nodes
            )
    # A $ref's siblings still apply (OpenAPI 3.0 ignores them, 3.1 allows them).
    raw_properties = node.get("properties")
    if isinstance(raw_properties, dict):
        for key, value in raw_properties.items():
            properties.setdefault(str(key), value)
    if node.get("additionalProperties") is False:
        state["closed"] = True
    for combiner in ("allOf", "anyOf", "oneOf"):
        branches = node.get(combiner)
        if isinstance(branches, list):
            for branch in branches:
                _walk_body_properties(
                    branch, spec, properties, state, seen_refs, seen_nodes
                )


def _body_shape(
    schema: Any, spec: dict[str, Any]
) -> tuple[dict[str, Any], bool] | None:
    """Merged ``(properties, accepts_extra)`` for an object body, else ``None``.

    ``None`` means the body schema is not an object (an array, a string, …) and
    therefore accepts no defaults at all. For an object, ``properties`` is the
    union of the root's properties and every ``allOf``/``anyOf``/``oneOf``
    branch's, and ``accepts_extra`` is true unless some branch declares
    ``additionalProperties: false`` — the merged schema is open by default, so
    a body that takes arbitrary keys keeps a default naming none of them.
    """
    if not isinstance(schema, dict):
        return None
    declared_type = schema.get("type")
    if isinstance(declared_type, list):
        if "object" not in declared_type:
            return None
    elif isinstance(declared_type, str):
        if declared_type != "object":
            return None
    elif not any(key in schema for key in _OBJECT_BODY_KEYWORDS):
        # No type and no object keyword: not a schema we can call an object.
        return None
    properties: dict[str, Any] = {}
    state = {"closed": False}
    _walk_body_properties(schema, spec, properties, state, frozenset(), set())
    return properties, not state["closed"]


def _sanitize_name(raw: str) -> str:
    """``[a-zA-Z0-9_-]{1,64}``: replace anything else and cap the length."""
    cleaned = _DISALLOWED_NAME_CHARS.sub("_", raw)[:64]
    return cleaned or "tool"


def _tool_name(method: str, path: str, operation: dict[str, Any]) -> str:
    operation_id = operation.get("operationId")
    raw = str(operation_id) if operation_id else f"{method}_{path}"
    return _sanitize_name(raw)


def _include_set(include: str | None) -> set[str] | None:
    if not include:
        return None
    names = {part.strip() for part in include.split(",") if part.strip()}
    return names or None


def _merge_parameters(
    path_params: Any, operation_params: Any, spec: dict[str, Any]
) -> list[dict[str, Any]]:
    """Path-level parameters plus operation-level ones, the operation winning."""
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for raw in list(path_params or []) + list(operation_params or []):
        param = _resolve_object(raw, spec, "parameter")
        if not isinstance(param, dict):
            continue
        name = param.get("name")
        where = param.get("in")
        if not name or not where:
            continue
        merged[(str(where), str(name))] = param
    return list(merged.values())


def _malformed_parameters(raw: Any) -> str | None:
    """Why an operation's ``parameters`` cannot be used, or ``None`` if usable.

    A ``$ref`` entry is accepted unexamined: it resolves through
    ``#/components/parameters`` in :func:`_merge_parameters`, and a broken
    pointer there already skips the operation with an ``OpenApiError``. Every
    other entry must carry the string ``name`` and ``in`` the builder reads.
    """
    if raw is None:
        return None
    if not isinstance(raw, list):
        return f"parameters must be a list, got {type(raw).__name__}"
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            return f"parameters[{index}] must be an object"
        if isinstance(entry.get("$ref"), str) and entry["$ref"]:
            continue
        name = entry.get("name")
        where = entry.get("in")
        if not (isinstance(name, str) and name) or not (
            isinstance(where, str) and where
        ):
            return f"parameters[{index}] needs a string name and in"
    return None


def parse_param_defaults(raw_values: list[str] | None) -> dict[str, str]:
    """``NAME=VALUE`` pairs from repeatable ``--param-default`` flags.

    A malformed pair is a configuration error (exit 2 at startup), never a
    silently dropped default: a connector configured with an empty dataset id
    would otherwise call the API with the field missing and fail deep inside a
    node.
    """
    defaults: dict[str, str] = {}
    for raw in raw_values or []:
        if not isinstance(raw, str) or "=" not in raw:
            raise OpenApiError(f"--param-default expects NAME=VALUE, got {raw!r}")
        name, value = raw.split("=", 1)
        name = name.strip()
        if not name:
            raise OpenApiError(f"--param-default expects NAME=VALUE, got {raw!r}")
        defaults[name] = value
    return defaults


def _extract_directive(operation: dict[str, Any]) -> dict[str, str] | None:
    """The ``x-mini-ork-extract`` mapping, or ``None`` when absent/unusable.

    A malformed directive is ignored rather than fatal: the tool keeps today's
    raw-response behaviour instead of taking the whole server down.
    """
    raw = operation.get("x-mini-ork-extract")
    if not isinstance(raw, dict):
        return None
    items = raw.get("items")
    text = raw.get("text")
    if not isinstance(items, str) or not items:
        return None
    if not isinstance(text, str) or not text:
        return None
    directive: dict[str, str] = {"items": items, "text": text}
    for key in ("score", "source", "error_code"):
        value = raw.get(key)
        if isinstance(value, str) and value:
            directive[key] = value
    return directive


def _build_tool(
    name: str,
    method: str,
    path: str,
    operation: dict[str, Any],
    path_params: Any,
    spec: dict[str, Any],
    param_defaults: dict[str, str] | None = None,
) -> tuple[Tool, frozenset[str]]:
    """Build one tool and report the field names this operation itself claims.

    The second element (declared parameter names plus merged body property
    names) lets ``_build_tools`` decide, once every operation is known, whether
    a default only an *open* body accepts really belongs to this operation or
    names another selected operation's field.
    """
    defaults = dict(param_defaults or {})
    properties: dict[str, Any] = {}
    required: list[str] = []
    parameters: list[dict[str, Any]] = []
    for param in _merge_parameters(path_params, operation.get("parameters"), spec):
        where = str(param.get("in"))
        if where not in {"path", "query", "header"}:
            continue
        pname = str(param.get("name"))
        schema = _resolve_refs(param.get("schema") or {"type": "string"}, spec)
        if not isinstance(schema, dict):
            schema = {"type": "string"}
        properties[pname] = schema
        is_required = bool(param.get("required"))
        if is_required:
            required.append(pname)
        parameters.append({"name": pname, "in": where, "required": is_required})

    body_required = False
    body_schema: dict[str, Any] | None = None
    request_body = _resolve_object(operation.get("requestBody"), spec, "requestBody")
    if isinstance(request_body, dict):
        content = request_body.get("content")
        if isinstance(content, dict):
            media = content.get("application/json")
            if isinstance(media, dict):
                body_schema = _resolve_refs(media.get("schema") or {"type": "object"}, spec)
                if not isinstance(body_schema, dict):
                    body_schema = {"type": "object"}
                body_required = bool(request_body.get("required"))

    extract = _extract_directive(operation)
    declared_names = {str(param["name"]) for param in parameters}
    shape = _body_shape(body_schema, spec) if body_schema is not None else None
    body_properties: dict[str, Any] = shape[0] if shape is not None else {}
    body_open = shape[1] if shape is not None else False

    # A default must name something the operation actually accepts: a declared
    # path/query/header parameter, or a body field the merged object schema
    # accepts — a property (allOf/anyOf/oneOf branches included, local $refs
    # resolved) or, when the schema is open (additionalProperties not false),
    # any name at all. A non-object body accepts none.
    #
    # An extracting tool flattens its body: every unconsumed argument becomes a
    # JSON field, so an unknown name there is indistinguishable from a typo and
    # would silently change the call. Openness therefore does not relax the
    # check for a flattened body; a name it does not declare stays dropped.
    open_accepts = shape is not None and body_open and extract is None
    defaults = {
        default_name: value
        for default_name, value in defaults.items()
        if default_name in declared_names
        or default_name in body_properties
        or open_accepts
    }

    # Coerce defaults aimed at array-typed body fields: `dataset_ids=a,b` means
    # the two-element list, not one id literally named "a,b".
    coerced_defaults: dict[str, Any] = {}
    body_default_names: set[str] = set()
    for default_name, raw_value in defaults.items():
        value: Any = raw_value
        prop = body_properties.get(default_name)
        if isinstance(prop, dict) and prop.get("type") == "array" and isinstance(raw_value, str):
            value = [part.strip() for part in raw_value.split(",") if part.strip()]
        if default_name not in declared_names:
            body_default_names.add(default_name)
        coerced_defaults[default_name] = value

    if body_schema is not None:
        body_required_fields = body_schema.get("required")
        if isinstance(body_required_fields, list):
            remaining = [n for n in body_required_fields if n not in coerced_defaults]
            body_schema = dict(body_schema)
            if remaining:
                body_schema["required"] = remaining
            else:
                body_schema.pop("required", None)
                body_required = False
        if extract is not None:
            # Flatten the body into top-level arguments for extracting tools, so
            # a caller passes {"query": ...} rather than {"body": {"query": ...}}.
            for prop_name, prop_schema in body_properties.items():
                properties.setdefault(str(prop_name), prop_schema)
            for req_name in body_schema.get("required") or []:
                if req_name not in required:
                    required.append(req_name)
            # The flattened shape has no `body` argument to require.
            body_required = False
        else:
            properties["body"] = body_schema
            if body_required:
                required.append("body")

    # A defaulted field is no longer required of the caller.
    for default_name in coerced_defaults:
        if default_name in required:
            required.remove(default_name)

    input_schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        input_schema["required"] = required
    description = str(
        operation.get("summary") or operation.get("description") or f"{method.upper()} {path}"
    )
    tool = Tool(
        name=name,
        method=method,
        path=path,
        description=description,
        input_schema=input_schema,
        parameters=tuple(parameters),
        body_required=body_required,
        body_schema=body_schema,
        param_defaults=coerced_defaults,
        body_default_names=frozenset(body_default_names),
        extract=extract,
        # Flattening is only meaningful when there is a body to flatten; an
        # extracting GET must not sprout a JSON request body from stray args.
        flatten_body=extract is not None and body_schema is not None,
    )
    own_names = frozenset(declared_names | set(body_properties))
    return tool, own_names


def _without_foreign_defaults(
    tool: Tool, own: frozenset[str], foreign: set[str]
) -> Tool:
    """Drop open-body defaults whose name another selected operation owns.

    An open body accepts any name by definition, but a default that names a
    *different* operation's declared parameter or body property belongs there,
    not here. Keeping it here would inject tool A's default into tool B's
    request.
    """
    kept = {
        name: value
        for name, value in tool.param_defaults.items()
        if name in own or name not in foreign
    }
    if kept == tool.param_defaults:
        return tool
    declared = {str(param["name"]) for param in tool.parameters}
    return replace(
        tool,
        param_defaults=kept,
        body_default_names=frozenset(name for name in kept if name not in declared),
    )


def build_tools(
    spec: dict[str, Any],
    *,
    allow_writes: bool = False,
    include: str | None = None,
    param_defaults: dict[str, str] | None = None,
) -> list[Tool]:
    """One ``Tool`` per selected operation; operations that cannot be built skip.

    A write method is selected only with ``--allow-writes``. A ``POST``
    operation that declares ``x-mini-ork-read-only: true`` marks a documented
    read (a search POST, for instance) safe to expose without the flag; on
    ``PUT``/``PATCH``/``DELETE``/``OPTIONS``/``TRACE`` the flag is ignored — the
    operation is skipped exactly like an unflagged write, and one stderr line
    records the refusal — so a spec cannot reclassify a destructive verb as a
    read.

    A remote (or otherwise unresolvable) ``$ref`` is an error for *that
    operation* only: it is logged and skipped, so the rest of a spec still
    serves instead of the whole server dying on one document. Two operations
    whose names collide after sanitising are a collision too — the second is
    skipped and logged rather than silently shadowing the first in
    ``tools_by_name``.

    A path item's ``parameters`` is validated like an operation's: a value that
    is not a list of parameter objects skips every operation under that path
    (one log line each) while the rest of the spec still serves.

    A ``RecursionError`` from a spec built in code (the loader already refuses
    recursive YAML aliases) surfaces as ``OpenApiError``, never as a bare
    interpreter fault.
    """
    try:
        return _build_tools(
            spec,
            allow_writes=allow_writes,
            include=include,
            param_defaults=param_defaults,
        )
    except RecursionError as exc:
        raise OpenApiError(
            "spec contains a recursive structure; refusing to build tools from it"
        ) from exc


def _build_tools(
    spec: dict[str, Any],
    *,
    allow_writes: bool,
    include: str | None,
    param_defaults: dict[str, str] | None,
) -> list[Tool]:
    include_set = _include_set(include)
    paths = spec.get("paths") or {}
    if not isinstance(paths, dict):
        raise OpenApiError("'paths' must be an object")
    tools: list[Tool] = []
    own_names: list[frozenset[str]] = []
    seen_names: dict[str, str] = {}
    for path, item in paths.items():
        if not isinstance(item, dict):
            continue
        path_params = item.get("parameters")
        path_malformed = _malformed_parameters(path_params)
        for method in _METHOD_ORDER:
            operation = item.get(method)
            if not isinstance(operation, dict):
                continue
            if method in _WRITE_METHODS and not allow_writes:
                if operation.get("x-mini-ork-read-only") is True:
                    if method != "post":
                        print(
                            f"[openapi-mcp] ignoring x-mini-ork-read-only on "
                            f"{method.upper()} {path}: only POST may be marked "
                            "read-only",
                            file=sys.stderr,
                        )
                        continue
                else:
                    continue
            name = _tool_name(method, str(path), operation)
            operation_id = operation.get("operationId")
            if include_set is not None:
                if name not in include_set and str(operation_id) not in include_set:
                    continue
            label = (
                str(operation_id)
                if isinstance(operation_id, str) and operation_id
                else f"{method.upper()} {path}"
            )
            if path_malformed is not None:
                print(
                    f"[openapi-mcp] skipping operation {label}: {path_malformed}",
                    file=sys.stderr,
                )
                continue
            malformed = _malformed_parameters(operation.get("parameters"))
            if malformed is not None:
                print(
                    f"[openapi-mcp] skipping operation {label}: {malformed}",
                    file=sys.stderr,
                )
                continue
            try:
                tool, claimed = _build_tool(
                    name, method, str(path), operation, path_params, spec, param_defaults
                )
            except OpenApiError as exc:
                print(f"[openapi-mcp] skipping operation {name}: {exc}", file=sys.stderr)
                continue
            if tool.name in seen_names:
                print(
                    f"[openapi-mcp] skipping operation {method.upper()} {path}: "
                    f"tool name {tool.name!r} is already used by "
                    f"{seen_names[tool.name]}",
                    file=sys.stderr,
                )
                continue
            seen_names[tool.name] = f"{method.upper()} {path}"
            tools.append(tool)
            own_names.append(claimed)
    # An open body accepts any name, so a default that another selected
    # operation declares as its own field must not spill into this one: a
    # default for tool A stays out of tool B's request. Keep an open-accepted
    # default only when no other operation claims the name.
    claimed_by_all: set[str] = set().union(*own_names) if own_names else set()
    tools = [
        _without_foreign_defaults(tool, own, claimed_by_all - own)
        for tool, own in zip(tools, own_names)
    ]
    # An unknown default is a server-wide finding, not a per-tool one: name it
    # once, and only when no selected operation accepted it at all. A default
    # some other tool accepts is not a typo, so nothing is printed for it.
    if param_defaults:
        accepted: set[str] = set()
        for tool in tools:
            accepted.update(tool.param_defaults)
        for default_name in param_defaults:
            if default_name not in accepted:
                print(
                    f"[openapi-mcp] ignoring --param-default {default_name}: "
                    "no selected operation accepts it",
                    file=sys.stderr,
                )
    return tools


# ── base URL, auth and HTTP ──────────────────────────────────────────────────


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A 3xx is the response; the bridge must never issue the next request."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N802
        return None


# Proxies are disabled and redirects are refused: this bridge talks to exactly
# the base URL it was given, which is also what makes the tests hermetic.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def validate_base_url(base_url: str, *, allow_insecure_http: bool = False) -> None:
    """``https`` anywhere; ``http`` only for loopback unless explicitly allowed."""
    parts = urllib.parse.urlsplit(base_url)
    if parts.scheme not in {"http", "https"}:
        # Name the scheme only: the URL may carry userinfo (and a password),
        # and a startup error is still a log line.
        raise OpenApiError(
            f"--base-url scheme {parts.scheme or '<none>'} is not http(s)"
        )
    # A scheme without a host (``https://``, ``https:///v1``, ``https://:443``)
    # parses cleanly but can never serve a request, so refuse it at startup
    # instead of failing opaquely at the first call. Name the scheme only: the
    # URL may carry userinfo we must keep out of logs.
    if not (parts.hostname or "").strip():
        raise OpenApiError(
            f"--base-url {parts.scheme}:// has no host; name the API host explicitly"
        )
    if parts.scheme == "http" and not allow_insecure_http:
        host = (parts.hostname or "").lower()
        if host not in _LOOPBACK_HOSTS:
            raise OpenApiError(
                "refusing plain http --base-url; use https, or pass "
                "--allow-insecure-http to accept a non-loopback host"
            )


def _reject_header_newlines(label: str, value: str) -> None:
    """Fail closed on CR/LF, naming the variable but never echoing the value.

    ``http.client`` rejects a header value with an embedded newline by raising
    ``ValueError`` whose text contains the value — for a token read out of a file
    (which often ends in ``\\n``) that would print the secret to stderr. Refusing
    at startup keeps the value out of any message.
    """
    if "\r" in value or "\n" in value:
        raise OpenApiError(
            f"{label}: value contains a carriage return or newline; header values "
            "cannot span lines (refusing to start)"
        )


def static_headers(auth_env: str | None, header_envs: list[str]) -> dict[str, str]:
    """Resolve the named auth/header variables, failing closed when unset."""
    headers: dict[str, str] = {}
    if auth_env:
        value = os.environ.get(auth_env)
        if value is None:
            raise OpenApiError(
                f"--auth-env {auth_env}: environment variable {auth_env} is not set"
            )
        _reject_header_newlines(f"--auth-env {auth_env}", value)
        headers["Authorization"] = f"Bearer {value}"
    for raw in header_envs:
        if "=" not in raw:
            raise OpenApiError(f"--header-env expects KEY=NAME, got {raw!r}")
        key, name = raw.split("=", 1)
        key, name = key.strip(), name.strip()
        if not key or not name:
            raise OpenApiError(f"--header-env expects KEY=NAME, got {raw!r}")
        _reject_header_newlines(f"--header-env {key}={name}", key)
        value = os.environ.get(name)
        if value is None:
            raise OpenApiError(
                f"--header-env {key}={name}: environment variable {name} is not set"
            )
        _reject_header_newlines(f"--header-env {key}={name}", value)
        headers[key] = value
    return headers


def _error_result(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _walk_json_path(node: Any, dotted: str) -> Any:
    """Follow a dotted path (``data.chunks``) through dicts and lists."""
    for token in str(dotted).split("."):
        if isinstance(node, dict):
            if token not in node:
                return _MISSING
            node = node[token]
        elif isinstance(node, list) and token.lstrip("-").isdigit():
            try:
                node = node[int(token)]
            except IndexError:
                return _MISSING
        else:
            return _MISSING
    return node


def _pretty_json(text: str) -> str:
    try:
        return json.dumps(json.loads(text), indent=2)
    except ValueError:
        return text


def _mismatch_result(payload: Any, status: int) -> dict[str, Any]:
    """Raw body plus a one-line note when the extract paths do not match."""
    note = (
        "[extract] response did not match the configured x-mini-ork-extract "
        "paths; showing the raw body."
    )
    return {
        "content": [{"type": "text", "text": note + "\n" + json.dumps(payload, indent=2)}],
        "isError": status >= 400,
    }


def _is_zero_code(value: Any) -> bool:
    """True only for a numeric zero (``0``, ``0.0``, ``"0"``), never ``None``.

    Some APIs report success as a float or a numeric string; an absent code is
    not a success and is handled as an error by the caller.
    """
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return value == 0
    if isinstance(value, str):
        try:
            return float(value) == 0.0
        except ValueError:
            return False
    return False


def _extract_response(text: str, extract: dict[str, str], status: int) -> dict[str, Any]:
    """Compact a JSON response into a numbered, citable list.

    Every mismatch falls back to the raw body; nothing in here raises, because
    an exception would become a JSON-RPC ``-32603`` instead of a usable answer.
    """
    try:
        payload = json.loads(text)
    except ValueError:
        return {"content": [{"type": "text", "text": text}], "isError": status >= 400}

    error_path = extract.get("error_code")
    if error_path:
        code = _walk_json_path(payload, error_path)
        if code is _MISSING:
            return _mismatch_result(payload, status)
        if not _is_zero_code(code):
            return {"content": [{"type": "text", "text": _pretty_json(text)}], "isError": True}

    items = _walk_json_path(payload, extract["items"])
    if not isinstance(items, list):
        return _mismatch_result(payload, status)

    lines: list[str] = []
    for index, item in enumerate(items[:_EXTRACT_MAX_ITEMS], start=1):
        if not isinstance(item, dict):
            return _mismatch_result(payload, status)
        content = _walk_json_path(item, extract["text"])
        if content is _MISSING:
            return _mismatch_result(payload, status)
        meta: list[str] = []
        score_path = extract.get("score")
        if score_path:
            score = _walk_json_path(item, score_path)
            if score is not _MISSING:
                meta.append(f"score {score}")
        source_path = extract.get("source")
        if source_path:
            source = _walk_json_path(item, source_path)
            if source is not _MISSING:
                meta.append(str(source))
        prefix = f"[{index}] ({' · '.join(meta)})" if meta else f"[{index}]"
        lines.append(f"{prefix} {str(content)[:_EXTRACT_MAX_TEXT]}")

    if not lines:
        return {
            "content": [{"type": "text", "text": "[extract] the response contained no items."}],
            "isError": status >= 400,
        }
    return {"content": [{"type": "text", "text": "\n".join(lines)}], "isError": status >= 400}


def call_tool(
    tool: Tool,
    arguments: Any,
    base_url: str,
    headers: dict[str, str],
) -> dict[str, Any]:
    """Perform the HTTP request behind one tool call and wrap it as MCP content."""
    caller_args = arguments if isinstance(arguments, dict) else {}
    # Defaults fill what the caller omitted; a caller value always wins.
    args: dict[str, Any] = dict(tool.param_defaults)
    args.update(caller_args)

    missing = [name for name in tool.input_schema.get("required", ()) if name not in args]
    if missing:
        # Fail before touching the network: the fixture server must see zero hits.
        return _error_result("missing required argument(s): " + ", ".join(missing))

    path = tool.path
    query: list[tuple[str, str]] = []
    request_headers = dict(headers)
    consumed = {"body"}
    for param in tool.parameters:
        name = param["name"]
        consumed.add(name)
        if name not in args:
            continue
        value = str(args[name])
        if param["in"] == "path":
            path = path.replace("{" + name + "}", urllib.parse.quote(value, safe=""))
        elif param["in"] == "query":
            query.append((name, value))
        elif param["in"] == "header":
            if "\r" in value or "\n" in value:
                # Same reason as static_headers: http.client would raise a
                # ValueError carrying the value, and the caller may have put a
                # secret there. Reject without echoing it.
                return _error_result(
                    f"header argument {name!r} contains a carriage return or newline"
                )
            request_headers[name] = value

    url = base_url.rstrip("/") + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    data = None
    if tool.flatten_body and tool.body_schema is not None:
        # Body fields arrived as top-level arguments; anything not consumed by
        # a declared path/query/header parameter belongs to the request body.
        body: Any = args.get("body")
        if not isinstance(body, dict):
            body = {key: value for key, value in args.items() if key not in consumed}
        if body:
            data = json.dumps(body).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
    elif "body" in args:
        body = args["body"]
        body_defaults = {
            name: value for name, value in tool.param_defaults.items()
            if name in tool.body_default_names
        }
        if body_defaults and isinstance(body, dict):
            merged = dict(body_defaults)
            merged.update(body)
            body = merged
        data = json.dumps(body).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")
    elif tool.body_default_names:
        # A body field default with no caller body: synthesize the body so the
        # default actually reaches the request.
        body = {
            name: value for name, value in tool.param_defaults.items()
            if name in tool.body_default_names
        }
        if body:
            data = json.dumps(body).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")

    try:
        request = urllib.request.Request(url, data=data, method=tool.method.upper())
        for key, value in request_headers.items():
            request.add_header(key, value)
        response = _OPENER.open(request, timeout=_REQUEST_TIMEOUT)
        try:
            status = int(getattr(response, "status", 0) or 0)
            body_bytes = response.read(_RESPONSE_CAP)
        finally:
            # Read the capped body first, then release the socket: a returned
            # response that is never closed leaks a connection per tool call.
            response.close()
    except urllib.error.HTTPError as exc:
        # Includes 3xx: with redirects disabled urllib raises, and the body the
        # API sent is still the useful answer.
        status = int(exc.code)
        try:
            body_bytes = exc.read(_RESPONSE_CAP)
        finally:
            # HTTPError doubles as the response; it must be closed too.
            exc.close()
    except (urllib.error.URLError, TimeoutError, OSError,
            http.client.HTTPException) as exc:
        return _error_result(f"request to {url} failed: {exc}")
    except ValueError:
        # http.client formats an offending header value into its ValueError;
        # an argument could be secret material, so never echo it.
        return _error_result("request could not be built: invalid URL or header value")

    text = body_bytes.decode("utf-8", "replace")
    if tool.extract:
        try:
            return _extract_response(text, tool.extract, status)
        except Exception as exc:  # compaction must never kill the reply
            print(
                f"[openapi-mcp] extract failed: {type(exc).__name__}",
                file=sys.stderr,
            )
            return {"content": [{"type": "text", "text": _pretty_json(text)}],
                    "isError": status >= 400}
    return {"content": [{"type": "text", "text": _pretty_json(text)}],
            "isError": status >= 400}


# ── JSON-RPC stdio loop ──────────────────────────────────────────────────────


def _write(stream: Any, message: dict[str, Any]) -> None:
    stream.write(json.dumps(message) + "\n")
    stream.flush()


def _dispatch(
    message: dict[str, Any],
    tools: list[Tool],
    tools_by_name: dict[str, Tool],
    base_url: str,
    headers: dict[str, str],
) -> tuple[bool, dict[str, Any] | None]:
    """``(should_reply, result_or_error)`` for one JSON-RPC message."""
    method = message.get("method")
    if method == "initialize":
        return True, {
            "protocolVersion": _PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "mini-ork-openapi", "version": "1.0.0"},
        }
    if method == "notifications/initialized":
        return False, None
    if method == "tools/list":
        return True, {"tools": [tool.as_mcp() for tool in tools]}
    if method == "tools/call":
        params = message.get("params")
        if not isinstance(params, dict):
            return True, _error_result("tools/call params must be an object")
        name = params.get("name")
        if not isinstance(name, str):
            return True, _error_result("tools/call needs a string tool name")
        tool = tools_by_name.get(name)
        if tool is None:
            return True, _error_result(f"unknown tool {name!r}")
        arguments = params.get("arguments")
        return True, call_tool(
            tool, arguments if isinstance(arguments, dict) else {}, base_url, headers
        )
    if method == "ping":
        return True, {}
    return True, None


def serve(
    tools: list[Tool],
    base_url: str,
    headers: dict[str, str],
    stdin: Any,
    stdout: Any,
) -> None:
    """Read newline-delimited JSON-RPC from ``stdin``, write replies to ``stdout``."""
    tools_by_name = {tool.name: tool for tool in tools}
    for line in stdin:
        text = line.strip()
        if not text:
            continue
        try:
            message = json.loads(text)
        except ValueError:
            _write(stdout, {"jsonrpc": "2.0", "id": None,
                            "error": {"code": -32700, "message": "parse error"}})
            continue
        if not isinstance(message, dict):
            continue
        has_id = "id" in message
        request_id = message.get("id")
        method = message.get("method")
        if method is None:
            continue  # a response to something we never asked; ignore
        try:
            should_reply, result = _dispatch(
                message, tools, tools_by_name, base_url, headers
            )
        except Exception as exc:  # one malformed message must not kill the server
            # Deliberately not str(exc): a header or token a caller supplied can
            # appear in an exception's text, and stderr is still a log line.
            print(
                f"[openapi-mcp] internal error handling {method!r}: "
                f"{type(exc).__name__}",
                file=sys.stderr,
            )
            if has_id:
                _write(stdout, {"jsonrpc": "2.0", "id": request_id,
                                "error": {"code": -32603,
                                          "message": "internal error"}})
            continue
        if not should_reply:
            continue
        if result is None:
            if has_id:
                _write(stdout, {"jsonrpc": "2.0", "id": request_id,
                                "error": {"code": -32601,
                                          "message": f"method not found: {method}"}})
            continue
        if has_id:
            _write(stdout, {"jsonrpc": "2.0", "id": request_id, "result": result})


# ── entrypoint ──────────────────────────────────────────────────────────────


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mini_ork.dispatch.openapi_mcp",
        description="Serve an OpenAPI 3.x document's operations as MCP tools.",
    )
    parser.add_argument("--spec", required=True, help="path to the OpenAPI document")
    parser.add_argument("--base-url", required=True, help="REST API base URL")
    parser.add_argument("--auth-env", help="send Authorization: Bearer $NAME")
    parser.add_argument(
        "--header-env",
        action="append",
        default=[],
        metavar="K=NAME",
        help="send header K with the value of environment variable NAME",
    )
    parser.add_argument("--allow-writes", action="store_true",
                        help="also expose POST/PUT/PATCH/DELETE operations")
    parser.add_argument("--include", help="comma-separated operationIds to keep")
    parser.add_argument(
        "--param-default",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="fill an omitted path/query/body field; removes it from inputSchema.required",
    )
    parser.add_argument("--allow-insecure-http", action="store_true",
                        help="accept a non-loopback plain http base URL")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        validate_base_url(args.base_url, allow_insecure_http=args.allow_insecure_http)
        headers = static_headers(args.auth_env, args.header_env)
        spec = load_spec(args.spec)
        param_defaults = parse_param_defaults(args.param_default)
        tools = build_tools(
            spec,
            allow_writes=args.allow_writes,
            include=args.include,
            param_defaults=param_defaults,
        )
    except OpenApiError as exc:
        print(f"openapi-mcp: {exc}", file=sys.stderr)
        return 2
    serve(tools, args.base_url, headers, sys.stdin, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
