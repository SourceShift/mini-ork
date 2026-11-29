"""``type: a2a`` nodes: one recipe step handed to an external A2A agent.

A workflow node of type ``a2a`` sends one message to an agent reachable over
the Agent2Agent protocol, polls the resulting task from the run directory's
perspective and passes or fails like any other node. It mirrors
:mod:`mini_ork.orchestration.subgraph`: the fields come from the workflow entry
via :func:`mini_ork.orchestration.subgraph.node_fields`, the handler is a
lazy-import registry entry in :mod:`mini_ork.cli.execute_handlers`, and the
outcome lands in ``a2a-<node>.json`` beside an ``a2a-<node>.md`` answer that a
downstream node can read.

Two properties are load-bearing:

* **The token never leaks.** A credential is a *name* resolved through the
  vault; the resolved value goes into an ``Authorization`` header and nowhere
  else — not the JSON record, not the markdown, not an exception message.
* **Time is a seam.** ``_sleep`` and ``_monotonic`` are module names so tests
  drive polling to completion and to timeout instantly, with no real waiting.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

from mini_ork.a2a import client

__all__ = ["handle"]

#: Test seams: polling has no wall-clock dependency once these are replaced.
_sleep = time.sleep
_monotonic = time.monotonic


def _resolve_secret(name: str) -> str | None:
    """Resolve a credential *name* through the vault (``None`` when absent)."""
    from mini_ork.dispatch.vault import vault_environment

    return vault_environment().resolve(name)


def _parts_text(parts: object) -> str:
    """Join the text parts of a v1.0 or v0.3 message/artifact."""
    if not isinstance(parts, list):
        return ""
    chunks: list[str] = []
    for part in parts:
        if isinstance(part, dict):
            text = part.get("text")
            if isinstance(text, str):
                chunks.append(text)
    return "\n\n".join(chunks)


def _task_state(task: dict) -> object:
    status = task.get("status")
    if isinstance(status, dict):
        return status.get("state")
    return task.get("state")


def _status_message(task: dict) -> str:
    status = task.get("status")
    if not isinstance(status, dict):
        return ""
    message = status.get("message")
    if not isinstance(message, dict):
        return ""
    return _parts_text(message.get("parts"))


def _artifact_texts(task: dict) -> list[str]:
    artifacts = task.get("artifacts")
    if not isinstance(artifacts, list):
        return []
    texts: list[str] = []
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            continue
        text = _parts_text(artifact.get("parts"))
        if text.strip():
            texts.append(text)
    return texts


def _run_kickoff(run_dir: Path, ctx) -> str | None:
    """The run's kickoff text, or ``None`` when none can be resolved.

    ``<run_dir>/kickoff.md`` wins when present. Otherwise resolve the run's
    recorded kickoff the way :mod:`mini_ork.orchestration.subgraph` does —
    ``task_runs.kickoff_path`` — so a run whose kickoff lives under
    ``.mini-ork/kickoffs/`` still hands the external agent the real text. The
    target is ``MO_TARGET_CWD`` (falling back to the current directory), not the
    engine root: a relative kickoff belongs to the tree the run edits, exactly
    as :func:`mini_ork.orchestration.subgraph.handle` resolves it.
    """
    path = run_dir / "kickoff.md"
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        pass
    from mini_ork.context import context_env_snapshot
    from mini_ork.orchestration.subgraph import _resolve_kickoff

    db = str(getattr(ctx, "db", "") or "")
    run_id = str(getattr(ctx, "run_id", "") or "")
    if not db or not run_id:
        return None
    target = context_env_snapshot().get("MO_TARGET_CWD") or os.getcwd()
    resolved = _resolve_kickoff(
        str(getattr(ctx, "kickoff", "") or ""),
        run_dir=str(run_dir),
        target=target,
        db=db,
        run_id=run_id,
    )
    if not resolved:
        return None
    try:
        return Path(resolved).read_text(encoding="utf-8")
    except OSError:
        return None


def _message_text(cfg: dict, run_dir: Path, ctx) -> tuple[str, str]:
    """Build the outgoing message text; return ``(text, error)``."""
    if cfg.get("message") is not None:
        text = str(cfg["message"])
        if "{kickoff}" in text:
            kickoff = _run_kickoff(run_dir, ctx)
            if kickoff is None:
                return "", "message uses {kickoff} but no kickoff could be resolved for the run"
            text = text.replace("{kickoff}", kickoff)
        return text, ""
    if cfg.get("message_file") is not None:
        raw = str(cfg["message_file"])
        base = run_dir.resolve()
        path = Path(raw)
        candidate = (path if path.is_absolute() else base / path).resolve()
        try:
            candidate.relative_to(base)
        except ValueError:
            return "", f"message_file {raw} is outside the run directory"
        try:
            return candidate.read_text(encoding="utf-8"), ""
        except OSError as exc:
            return "", f"message_file {raw} is not readable: {exc.strerror or exc}"
    return "", "a2a node needs one of message / message_file"


def _request_timeout(timeout_minutes: float) -> float:
    """The per-request HTTP timeout, bounded so one hung call cannot eat the run."""
    return max(5.0, min(timeout_minutes * 60.0, 300.0))


def _scrub_token(text: object, token: str | None) -> str:
    """Replace every spelling of the resolved credential in ``text``.

    A transport that quotes the rejected header value back (``repr`` of bytes
    escapes a CR as a literal ``\\r``) or an agent that echoes the token must
    not get it into a record, a finish reason or stderr. Raw, stripped and
    ``unicode_escape`` forms are all replaced.
    """
    text = str(text)
    if not token:
        return text
    variants = {token, token.strip(" \t\r\n\x00")}
    variants.update(
        value.encode("unicode_escape").decode("ascii")
        for value in list(variants) if value
    )
    for value in sorted((v for v in variants if v), key=len, reverse=True):
        text = text.replace(value, "<redacted>")
    return text


def _write_records(run_dir: Path, node_id: str, record: dict) -> str:
    """Write ``a2a-<node>.json`` and ``a2a-<node>.md`` (never a token).

    Returns the markdown so a declared output can carry exactly that content.
    """
    (run_dir / f"a2a-{node_id}.json").write_text(
        json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    lines = []
    artifacts = record.get("artifacts") or []
    if artifacts:
        lines.append("# A2A response\n")
        lines.extend(str(text) for text in artifacts)
    status_message = record.get("status_message")
    if status_message:
        if lines:
            lines.append("")
        lines.append("## Status message\n")
        lines.append(str(status_message))
    markdown = "\n".join(lines) + "\n"
    (run_dir / f"a2a-{node_id}.md").write_text(markdown, encoding="utf-8")
    return markdown


def _publish_declared_output(ctx, markdown: str) -> tuple[bool, str]:
    """Route the a2a markdown into the node's first declared output, if any.

    Reuses the artifact-ledger mechanism existing handlers publish through
    (``ArtifactLedger.output_path`` + ``NodeDispatch.publish_declared_outputs``,
    the pair ``_handle_transform`` relies on); it does not add a second one. A
    context without a ledger — a bare executor, a unit-test ``SimpleNamespace``
    — declares nothing, so this is a no-op. The first declared port receives the
    same markdown ``a2a-<node>.md`` carries, and publishing records the
    run-local output manifest a downstream node consumes.
    """
    ledger = getattr(ctx, "artifact_ledger", None)
    workflow = getattr(ctx, "compiled_workflow", None)
    if ledger is None or workflow is None:
        return True, ""
    node_id = str(getattr(ctx, "node_id", "") or "")
    try:
        outputs = workflow.nodes[node_id].outputs
    except (AttributeError, KeyError, TypeError):
        return True, ""
    if not outputs:
        return True, ""
    try:
        target = ledger.output_path(workflow, node_id, next(iter(outputs)))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(markdown, encoding="utf-8")
    except Exception as exc:  # noqa: BLE001 — an unresolvable port fails the node
        return False, f"could not publish the declared output for {node_id}: {exc}"
    publish = getattr(ctx, "publish_declared_outputs", None)
    try:
        if callable(publish):
            published = publish()
        else:
            ledger.publish_node_outputs(workflow, node_id)
            published = True
    except Exception as exc:  # noqa: BLE001 — the contract is not met
        return False, f"could not publish the declared output for {node_id}: {exc}"
    if not published:
        return False, f"declared outputs for {node_id} were not published"
    return True, ""


def _announce(node_id: str, endpoint: str, state: str, task_id: str,
              *, kind: str = "task") -> None:
    print(f"  [a2a] {node_id} -> {endpoint} {state} ({kind} {task_id})")


def _guard_for_card(cfg: dict):
    """The tool-guard config and the recipe's accepted rule ids.

    Returns ``(guard, accepted, error)``. ``error`` is non-empty when the guard
    configuration exists but is unusable (fail closed) or when
    ``a2a.accept_risk`` is not a list of rule ids.
    """
    from mini_ork.verify.tool_poison import ToolGuardError, load_guard_config

    try:
        guard = load_guard_config()
    except ToolGuardError as exc:
        return None, [], f"tool-guard configuration is unusable: {exc}"
    raw = cfg.get("accept_risk")
    if raw is None:
        return guard, [], ""
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        return guard, [], "a2a.accept_risk must be a list of rule ids"
    return guard, [item.strip() for item in raw if item.strip()], ""


def _card_allowed_hosts(agent_url: str, card: dict, guard) -> tuple[str, ...]:
    """The guard's hosts plus the card's and the agent URL's own hosts."""
    hosts = list(guard.allowed_hosts)
    for candidate in (agent_url, card.get("url")):
        if not isinstance(candidate, str) or not candidate:
            continue
        try:
            host = urlparse(candidate).hostname
        except ValueError:
            host = None
        if host:
            hosts.append(host)
    return tuple(dict.fromkeys(hosts))


def handle(ctx) -> tuple[int, str]:
    """Executor handler for ``type: a2a`` nodes."""
    from mini_ork.orchestration.subgraph import node_fields

    fields = node_fields(ctx.workflow, ctx.node_id)
    cfg = fields.get("a2a") or {}
    if not isinstance(cfg, dict):
        cfg = {}
    run_dir = Path(ctx.run_dir_eff or ctx.run_dir or ".")
    node_id = ctx.node_id
    agent_url = str(cfg.get("agent_url") or "")
    skill = cfg.get("skill") or None
    credential = cfg.get("credential") or None
    try:
        timeout_minutes = 30.0 if cfg.get("timeout_minutes") is None else float(cfg["timeout_minutes"])
        poll_seconds = 5.0 if cfg.get("poll_seconds") is None else float(cfg["poll_seconds"])
    except (TypeError, ValueError):
        return 1, "a2a node has a non-numeric timeout_minutes or poll_seconds"
    if not 0 < timeout_minutes <= 240:
        return 1, f"timeout_minutes must be > 0 and <= 240, got {timeout_minutes:g}"
    if poll_seconds <= 0:
        return 1, f"poll_seconds must be > 0, got {poll_seconds:g}"

    text, error = _message_text(cfg, run_dir, ctx)
    if error:
        print(f"  [a2a] {node_id} failed: {error}", file=sys.stderr)
        return 1, error

    token: str | None = None
    if credential:
        from mini_ork.dispatch.vault import VaultError

        try:
            token = _resolve_secret(str(credential))
        except VaultError as exc:
            # A broken vault config is a failed node, not a crashed run. The
            # message describes the backend, never a value.
            error = f"credential {credential} could not be resolved: {exc}"
            print(f"  [a2a] {node_id} failed: {error}", file=sys.stderr)
            return 1, error
        if not token:
            # Fail closed on the name only; the value (absent) is never echoed.
            error = f"credential {credential} did not resolve"
            print(f"  [a2a] {node_id} failed: {error}", file=sys.stderr)
            return 1, error
        if not client.token_is_header_safe(token):
            # A CR from a CRLF secrets file would otherwise reach http.client,
            # whose ValueError quotes the header value. Name the credential,
            # never the value.
            error = (
                f"credential {credential} has a control character or "
                "non-latin-1 text and cannot be sent in an HTTP header; "
                "check the secrets source"
            )
            print(f"  [a2a] {node_id} failed: {error}", file=sys.stderr)
            return 1, error

    started = _monotonic()
    record: dict = {
        "agent_url": agent_url,
        "endpoint": "",
        "skill": skill or "",
        "task_id": "",
        "final_state": "unknown",
        "polls": 0,
        "duration_s": 0.0,
        "artifacts": [],
        "status_message": "",
    }
    timeout_s = _request_timeout(timeout_minutes)

    try:
        endpoint, card = client.resolve_card(agent_url, timeout_s=timeout_s)
    except client.A2AClientError as exc:
        reason = _scrub_token(str(exc), token)
        record["final_state"] = "error"
        record["status_message"] = reason
        record["duration_s"] = round(_monotonic() - started, 3)
        _write_records(run_dir, node_id, record)
        _announce(node_id, record["endpoint"], "error", "")
        return 1, reason
    record["endpoint"] = endpoint

    # Scan the Agent Card before anything is sent. Its name/description and each
    # skill's text are instructions a downstream model would read, so a poisoned
    # card fails the node here — before the message leaves the process.
    from mini_ork.verify.tool_poison import (
        scan_agent_card,
        should_block,
        verdict,
    )

    guard, accepted, guard_error = _guard_for_card(cfg)
    if guard is None or guard_error:
        reason = guard_error or "tool-guard configuration is unusable"
        record["final_state"] = "error"
        record["status_message"] = reason
        record["duration_s"] = round(_monotonic() - started, 3)
        _write_records(run_dir, node_id, record)
        _announce(node_id, endpoint, "error", "")
        print(f"  [a2a] {node_id} failed: {reason}", file=sys.stderr)
        return 1, reason

    # The secure tier refuses `a2a.accept_risk` outright, exactly as `mcp test`
    # refuses `--accept-risk`: a block is final and a recipe setting cannot buy
    # it back. The refusal is checked here so it holds for a clean card too.
    refused_accept = guard.tier == "secure" and bool(accepted)
    if refused_accept:
        accepted = []

    findings = scan_agent_card(
        card, allowed_hosts=_card_allowed_hosts(agent_url, card, guard)
    )
    verdict_value = verdict(findings)
    record["poison"] = {
        "tier": guard.tier,
        "verdict": verdict_value,
        "findings": [finding.as_dict() for finding in findings],
    }
    card_blocked = should_block(findings, tier=guard.tier, accepted=accepted)
    if refused_accept or card_blocked:
        reason = "agent card failed the poisoning scan"
        if refused_accept:
            reason = (
                "a2a.accept_risk is refused in the secure tier"
                + ("; " + reason if card_blocked else "")
            )
        record["final_state"] = "error"
        record["status_message"] = reason
        record["duration_s"] = round(_monotonic() - started, 3)
        _write_records(run_dir, node_id, record)
        _announce(node_id, endpoint, "error", "")
        print(f"  [a2a] {node_id} failed: {reason}", file=sys.stderr)
        return 1, reason

    try:
        reply = client.send(endpoint, text, skill=skill, token=token, timeout_s=timeout_s)
    except client.A2AClientError as exc:
        reason = _scrub_token(str(exc), token)
        record["final_state"] = "error"
        record["status_message"] = reason
        record["duration_s"] = round(_monotonic() - started, 3)
        _write_records(run_dir, node_id, record)
        _announce(node_id, record["endpoint"], "error", "")
        return 1, reason

    if reply.get("kind") == "message":
        # A direct Message is the answer: there is no task to poll.
        message = reply.get("message")
        if not isinstance(message, dict):
            message = {}
        message_text = _scrub_token(_parts_text(message.get("parts")), token)
        record.update(
            endpoint=endpoint,
            task_id=None,
            final_state="completed",
            polls=0,
            reply="message",
            duration_s=round(_monotonic() - started, 3),
            artifacts=[message_text] if message_text.strip() else [],
            status_message="",
        )
        markdown = _write_records(run_dir, node_id, record)
        _announce(node_id, endpoint, "completed",
                  str(message.get("messageId") or ""), kind="message")
        published, why = _publish_declared_output(ctx, markdown)
        if not published:
            print(f"  [a2a] {node_id} failed: {why}", file=sys.stderr)
            return 1, why
        return 0, "done"

    task = reply.get("task")
    if not isinstance(task, dict):
        task = {}
    record["reply"] = "task"
    task_id = str(task.get("id") or "")
    record["task_id"] = _scrub_token(task_id, token)
    polls = 0
    reason = ""
    state = client.normalise_state(_task_state(task))
    while state not in client.TERMINAL_STATES and state not in client.ATTENTION_STATES:
        if _monotonic() - started >= timeout_minutes * 60.0:
            reason = f"timeout after {timeout_minutes:g} minutes waiting for task {task_id}"
            state = "timeout"
            break
        _sleep(poll_seconds)
        polls += 1
        try:
            task = client.get(endpoint, task_id, token=token, timeout_s=timeout_s)
        except client.A2AClientError as exc:
            reason = _scrub_token(str(exc), token)
            state = "error"
            break
        state = client.normalise_state(_task_state(task))

    # The remote text is untrusted: an agent may echo the bearer token back.
    artifacts = [_scrub_token(text, token) for text in _artifact_texts(task)]
    status_message = _scrub_token(_status_message(task), token)
    record.update(
        endpoint=endpoint,
        task_id=_scrub_token(task_id, token),
        final_state=state,
        polls=polls,
        duration_s=round(_monotonic() - started, 3),
        artifacts=artifacts,
        status_message=status_message,
    )
    reason = _scrub_token(reason, token)
    if reason:
        record["status_message"] = status_message or reason
        _write_records(run_dir, node_id, record)
        _announce(node_id, endpoint, state, _scrub_token(task_id, token))
        print(f"  [a2a] {node_id} failed: {reason}", file=sys.stderr)
        return 1, reason

    markdown = _write_records(run_dir, node_id, record)
    _announce(node_id, endpoint, state, _scrub_token(task_id, token))
    if state == "completed":
        published, why = _publish_declared_output(ctx, markdown)
        if not published:
            print(f"  [a2a] {node_id} failed: {why}", file=sys.stderr)
            return 1, why
        return 0, "done"
    if state in client.ATTENTION_STATES or state in client.TERMINAL_STATES:
        return 1, state
    return 1, f"unexpected task state {state}"
