"""The sole mini-ork executor implementation.

This module owns the node lifecycle orchestration: workflow selection, bounded
process-isolated dispatch, verification, checkpointing, and failure
propagation. Cohesive concerns live in dedicated modules and are re-exported
here for backward compatibility:

    mini_ork.dispatch.routing     — lane fallback chains + routing policy registry
    mini_ork.learning.writeback   — reward contract + GRPO advantage writeback
    mini_ork.cli.publisher        — publish gates + artifact delivery + commit
    mini_ork.context              — the MINI_ORK_*/MO_* environment contract

The LLM call remains an injectable external boundary through ``dispatch_fn``;
native tests use deterministic dispatchers and never spend provider credits.

Key public contracts:
    reward_from_status(status, verdict)     — status/verdict → GRPO reward
    dispatch_chain(node_type, lead)         — role-aware fallback lane chain (deduped)
    learning_static_lane(node_type, lane)   — static lane synthesis for unpinned nodes
    finish_reason_for_failure(rc, text)     — rc/text → finish reason
    infer_trace_code_region(payload)        — files_written → top-level code region
    learning_update_conductor_outcomes(db)  — resolve pending conductor decisions
    write_grpo_advantages(db)               — GRPO group-relative advantage writeback
    set_status / charge_node_cost           — per-node DB status + cost writes
    apply_impl_output                       — 'capture coin-flip' diff/fenced-block applier
    dispatch_node(...)                      — LIVE per-node routing (LLM = seam)
    main(..., dispatch_fn=)                 — full run: dry-run OR live per-node dispatch
"""
from __future__ import annotations

import contextlib
import concurrent.futures
import glob
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import traceback
import uuid
from dataclasses import dataclass
from typing import Callable  # noqa: F401 -- compatibility re-export for handlers

from mini_ork import run_status as _run_status
from mini_ork.context import (  # noqa: F401 -- compatibility re-exports
    ENV_DISPATCH_CHAIN,
    ENV_NODE_ID,
    ENV_RESUME_SESSION_ID,
    ENV_RUN_DIR,
    ENV_TARGET_CWD,
    RunContext,
    apply_env_overrides,
    context_env,
    context_env_snapshot,
    node_env_overrides,
    publish_env,
    run_context_scope,
)
# Per-node human review gate: ``REVIEW_PAUSE_RC`` is the exit code a node
# returns when the executor parks the run for a human sign-off instead of
# dispatching descendants. Mirror of ``mini_ork/gates/node_review.py``'s
# constant so the executor can name the rc on both sides of the gate.
from mini_ork.gates.node_review import REVIEW_PAUSE_RC  # noqa: F401


# ── extracted modules (re-exported contracts; definitions live in the modules) ──
from mini_ork.learning.writeback import (  # noqa: F401
    learning_update_conductor_outcomes,
    reward_from_status,
    write_grpo_advantages,
)
from mini_ork.dispatch.routing import (  # noqa: F401
    dispatch_chain,
    last_route_provenance,
    learning_governed_lane,
    learning_static_lane,
    policy_route_lane,
)
from mini_ork.cli.publisher import (  # noqa: F401
    _envsubst,
    _publisher_try_commit_files,
    is_rubric_prescreen,
    publisher_node,
)
from mini_ork.runtime.run_roots import (  # noqa: F401
    RunRoots,
    load_run_roots,
    persist_run_roots,
    resolve_run_roots,
)
from mini_ork.runtime.contract import run_check  # noqa: F401 -- routing helper
from mini_ork.execute_compat import normalize_implementer_summary, write_json_atomic
from mini_ork.orchestration import fresh_retry
from mini_ork.recovery.condition import evaluate_condition
from mini_ork.recovery.dag import CompiledRetryEdge
from mini_ork.stores import revise_rounds
from mini_ork.verify import levels as _levels
from mini_ork.verify.check_log import failing_sections
from mini_ork.workflow import review_ledger

# Sentinel finish_reason set when a `retries` edge fires from its `condition:`
# predicate (rather than from a non-zero exit). The value is opaque to the
# executor; ``_revise_failure_section`` only branches on it to pick the
# compact-JSON-dump fallback (C4 of p1-1-condition-edges). The rc channel stays
# authoritative; the predicate only ever fires when ``rc == 0``.
CONDITION_FIRED_FINISH_REASON = "condition_fired"

_SEP = "\x1f"
_NODE_TYPE_ORDER = ("planner", "researcher", "transform", "implementer", "reviewer", "verifier",
                    "reflector", "publisher", "rollback")


# RBF-22a: a remote node-agent outage is a named, retryable failure — not the
# generic ``error`` that made the orchestrator blame the verifier. The dispatch
# seam's contract with every handler is ``(rc, text)``, so
# ``_default_llm_dispatch`` tags the captured text with this sentinel and
# ``finish_reason_for_failure`` reads the precise class back out of it.
REMOTE_UNAVAILABLE_FINISH_REASON = "remote_unavailable"
_REMOTE_UNAVAILABLE_SENTINEL = "dispatch_failure_class=remote_unavailable"


def _is_remote_unavailable(exc: BaseException) -> bool:
    """True when ``exc`` is a remote-outage exception the dispatch wraps.

    Both modules are imported on the exception path only: ``remote`` pulls the
    sandbox registry, and a plain failed dispatch (the common case) must not
    pay for it. A missing module degrades to "not a remote outage" rather than
    masking the original failure.
    """
    classes: list[type[BaseException]] = []
    try:
        from mini_ork.remote.providers.base import ProviderUnavailableError
        classes.append(ProviderUnavailableError)
    except Exception:  # noqa: BLE001 — classification is best-effort
        pass
    try:
        from mini_ork.runtime.backends.remote import RemoteUnavailableError
        classes.append(RemoteUnavailableError)
    except Exception:  # noqa: BLE001
        pass
    return isinstance(exc, tuple(classes))


def finish_reason_for_failure(rc, text: str = "") -> str:
    text = str(text or "")
    if _REMOTE_UNAVAILABLE_SENTINEL in text:
        return REMOTE_UNAVAILABLE_FINISH_REASON
    rc = int(rc) if str(rc).lstrip("-").isdigit() else 1
    if rc == 124:
        return "timeout"
    if rc == 43 or "lane_fuse_open" in (text or ""):
        return "error"
    if "cost_circuit_open" in (text or ""):
        return "cost_limit"
    return "error"


# Reward hygiene: finish_reasons that mark an INFRA exit the agent never
# controlled — a watchdog timeout or a cost-circuit trip. A node that aborts
# for one of these never got a fair chance to produce a fix, so its low reward
# must not enter the group-relative advantage the learning loop trains on
# (see mini_ork/learning/writeback.py). These two reasons only ever accompany a
# forced abort, never a capability outcome, so keying on them alone is safe.
# Genuine capability failures (test-red / apply-fail / reviewer reject) carry
# finish_reason 'error' and stay learnable. lane-fuse (rc43) currently collapses
# into 'error' upstream and empty-text rc=0 lanes trace as success — both are a
# finer detection problem deferred to the layered-reward slice.
# ``impl_blocked`` is an implementer that stopped at a real wall and said so:
# scoring it as a loss would teach routing to prefer a lane that pushes on and
# fakes a result.
_NON_LEARNABLE_FINISH_REASONS = frozenset({"timeout", "cost_limit", "impl_blocked"})

# Publisher outcomes that return rc 0 (the withheld edit must survive) while
# nothing was published. A "success" node end carrying one of these is not a
# landed effect — see ``_cp``.
_WITHHELD_PUBLISH_FINISH_REASONS = frozenset(
    {"publish_abstain", "publish_abstained", "levels_unverified"})


def _is_landed_effect_end(status: str, finish_reason: str) -> bool:
    """Whether a node end proves its declared effect actually landed.

    Only a ``success`` end can close an effect record, and a publisher that
    withheld the publish ends ``success`` with rc 0 (the withheld edit must
    survive) while nothing was published — so its finish reason disqualifies
    it. Closing the record there would record a withheld publish as a landed
    effect, the same silent-green shape the run verdict check exists to catch.
    """
    return status == "success" and finish_reason not in _WITHHELD_PUBLISH_FINISH_REASONS


def is_non_learnable_exit(finish_reason: str) -> bool:
    return (str(finish_reason) or "").lower() in _NON_LEARNABLE_FINISH_REASONS


def infer_trace_code_region(payload: str) -> str:
    """files_written → the top-level dir of the first in-repo relative file
    ('(root)' for root-level files). Verbatim transcription of the bash's
    embedded python; returns '' when nothing maps (bash prints nothing)."""
    try:
        data = json.loads(payload or "{}")
    except json.JSONDecodeError:
        return ""
    run_dir = context_env("MINI_ORK_RUN_DIR") or os.environ.get("RUN_DIR") or ""
    roots = [context_env("MO_TARGET_CWD") or "", context_env("MINI_ORK_ROOT") or "", os.getcwd()]
    roots = [os.path.abspath(r) for r in roots if r]

    def _decode_files(value):
        if isinstance(value, list):
            return value
        if isinstance(value, str):
            s = value.strip()
            if not s:
                return []
            try:
                decoded = json.loads(s)
            except json.JSONDecodeError:
                return [s]
            return decoded if isinstance(decoded, list) else []
        return []

    def _relativize(path):
        if not isinstance(path, str):
            return None
        p = path.strip()
        if not p or "://" in p:
            return None
        if run_dir:
            run_abs = os.path.abspath(run_dir)
            p_abs = os.path.abspath(p) if os.path.isabs(p) else os.path.abspath(os.path.join(os.getcwd(), p))
            try:
                if os.path.commonpath([run_abs, p_abs]) == run_abs:
                    return None
            except ValueError:
                pass
        if os.path.isabs(p):
            p_abs = os.path.abspath(p)
            for root in roots:
                try:
                    if os.path.commonpath([root, p_abs]) == root:
                        return os.path.relpath(p_abs, root)
                except ValueError:
                    continue
            return None
        return p

    for raw in _decode_files(data.get("files_written")):
        rel = _relativize(raw)
        if not rel:
            continue
        rel = rel.replace("\\", "/")
        while rel.startswith("./"):
            rel = rel[2:]
        if not rel or rel.startswith("../"):
            continue
        return rel.split("/", 1)[0] if "/" in rel else "(root)"
    return ""


def _is_bytecode_path(rel: str) -> bool:
    """A compiled artifact is not a change (RB-43).

    pytest's own run writes ``__pycache__/*.pyc`` into the target tree, so an
    implementer that changed nothing otherwise looked ``implemented`` and its
    diffstat counted bytecode. Exclude any path with a ``__pycache__`` segment
    or a ``.pyc``/``.pyo`` suffix from every harvest surface. The check runs on
    the repo-relative path (the segment test needs that form), not on the
    absolute realpath callers record in ``files_changed``.
    """
    norm = rel.replace("\\", "/")
    return "__pycache__" in norm.split("/") or norm.endswith((".pyc", ".pyo"))


def _target_repo_changed_files() -> list[str]:
    """Repo-relative paths git sees as changed in the TARGET repo, so an
    implementer trace's code_region reflects the edited source — not the
    .mini-ork run-log path passed as output_file (which relativizes to
    '.mini-ork' when MINI_ORK_RUN_DIR is unset). Covers unstaged tracked
    edits (`git diff --name-only`) plus new untracked files (`ls-files
    --others --exclude-standard`, which honours .gitignore so .mini-ork/runs
    artifacts never leak in). Best-effort: any git failure yields [] and the
    caller falls back to the impl.log path (prior behaviour)."""
    target = context_env("MO_TARGET_CWD") or ""
    if not target or not os.path.isdir(target):
        return []
    files: list[str] = []
    for args in (["diff", "--name-only"], ["ls-files", "--others", "--exclude-standard"]):
        try:
            r = subprocess.run(["git", "-C", target, *args],
                               capture_output=True, text=True, timeout=10)
        except Exception:
            continue
        if r.returncode != 0:
            continue
        for line in r.stdout.splitlines():
            p = line.strip()
            if p and p not in files:
                files.append(p)
    return files


# ── orchestration backbone (NODE_IDS assembly + DAG loop + dry-run) ──
#
# The live per-node LLM execution (_dispatch_node's non-dry-run branches) is the
# remaining integration-gated increment; main() below fully ports the
# deterministic orchestration — node assembly, dispatch-mode routing, the
# dry-run dispatch plan, verdict.json + status — all parity-gated against the
# live bash --dry-run. A live dispatch raises NotImplementedError unless a
# dispatch_fn seam is supplied.

def nodes_from_workflow(wf_path: str) -> list[str]:
    """Compile workflow.yaml into the executor's legacy 8-field node tuples.

    Legacy workflows retain declaration order. A workflow that opts into
    explicit artifact ports is scheduled in its compiler-validated topological
    order, so a consumer cannot race a producer just because its YAML position
    happened to be convenient.
    """
    from mini_ork.workflow import compile_workflow

    compiled = compile_workflow(wf_path)
    order = compiled.topological_order if compiled.bindings else compiled.declared_order
    return [compiled.nodes[node_id].dispatch_fields(_SEP) for node_id in order]


def nodes_from_plan(plan_path: str, wf_path: str = "") -> list[str]:
    """plan.json.decomposition (+ optional workflow.yaml lane/prompt lift) → NODE_IDS. Verbatim."""
    try:
        import yaml
    except ImportError:
        yaml = None
    with open(plan_path) as f:
        p = json.load(f)
    wf_by_name = {}
    if wf_path and yaml is not None and os.path.isfile(wf_path):
        try:
            with open(wf_path) as wf:
                wf_data = yaml.safe_load(wf) or {}
            for node in (wf_data.get("nodes") or []):
                name = str(node.get("name") or "")
                if not name:
                    continue
                wf_by_name[name] = {
                    "model_lane": str(node.get("model_lane") or "") or None,
                    "prompt_ref": str(node.get("prompt_ref") or "") or None,
                    "verifier_ref": str(node.get("verifier_ref") or "") or None,
                    "dispatch_mode": str(node.get("dispatch_mode") or "serial")}
        except Exception:
            wf_by_name = {}

    def _wf_lookup(nid):
        if nid in wf_by_name:
            return wf_by_name[nid]
        u = nid.replace("-", "_")
        if u in wf_by_name:
            return wf_by_name[u]
        d = nid.replace("_", "-")
        if d in wf_by_name:
            return wf_by_name[d]
        return None

    out = []
    for step in p.get("decomposition", []):
        nid = step.get("id", "")
        ntyp = step.get("node_type") or "implementer"
        if not nid or not ntyp:
            continue
        desc = (step.get("description", "") or "").replace(_SEP, " ")
        wf = _wf_lookup(nid) or {}
        model_lane = step.get("model_lane") or (wf.get("model_lane") or ntyp)
        prompt_ref = step.get("prompt_ref") or wf.get("prompt_ref") or ""
        verifier_ref = step.get("verifier_ref") or wf.get("verifier_ref") or ""
        dispatch_mode = step.get("dispatch_mode") or wf.get("dispatch_mode") or "serial"
        out.append(_SEP.join([nid, ntyp, desc, prompt_ref, dispatch_mode, verifier_ref, model_lane, ""]))
    return out


def _dry_dispatch_node(fields, filter_node_type, fail_count, out):
    """The dry-run branch of _dispatch_node: gates + the plan line. Appends to
    `out`. Returns whether it counted as dispatched (for the plan line count)."""
    node_id, node_type, node_desc, model_lane = fields[0], fields[1], fields[2], fields[6]
    if filter_node_type and node_type != filter_node_type:
        return
    if node_type == "rollback" and fail_count == 0:
        out.append("  [skip] rollback — no failures (escalates_to edge not triggered)")
        return
    # dry-run: _mo_policy_route_lane returns current_lane unchanged
    out.append(f"[dry-run] would dispatch node_id={node_id} node_type={node_type} "
               f"model_lane={model_lane}: {node_desc}")


def _resolve_dispatch_mode(override, wf_path) -> str:
    if override:
        return override
    if wf_path and os.path.isfile(wf_path):
        try:
            import yaml
            return (yaml.safe_load(open(wf_path)) or {}).get("dispatch_mode") or "serial"
        except Exception:
            return "serial"
    return "serial"


# ContextNest atom ids are cn-<hex> tokens (verified shape cn-[a-f0-9]{8,40}).
# The pre-existing hook (subagent-stop.sh) parsed these out of the prefetch
# file the planner/worker rendered; the run-verdict settle reuses the same
# pattern so the atom set the settle rewards is the same one the hook would
# have rewarded at subagent-completion time. Kept module-level (rather than
# nested in the settle helper) so the byte-stability tests can spot-check the
# pattern once.
_CN_ATOM_ID_RE = re.compile(r"cn-[a-f0-9]{8,40}")


def _collect_cn_atom_ids(run_dir: str) -> list[str]:
    """Gather every CN atom id the run was given, deduped, order-preserved.

    Sources, in priority order:

    1. ``<run_dir>/cn_prefetch/*.md`` — the per-worker prefetch records the
       ``subagent-prefetch.sh`` hook wrote via
       ``mini_ork.cli.cn_hook._prefetch``. The rendered atoms section embeds
       ``cn-<hex>`` ids inline (see :func:`mini_ork.cn_client.render_atoms_md`),
       so a regex sweep is exact and matches every atom the worker saw.

    2. ``<run_dir>/learned/<node>.json`` ``sources`` records — the
       ``_write_learned_record`` shape (execute_handlers.py:315) lists one
       dict per row the LLM actually received. The ids are not always CN
       atom ids (preferences and steering rows are local), but the JSON may
       carry a ``cn-`` token in a text / id field worth crediting. We only
       sweep the explicit CN-shape fields (``atom_id``, ``id``) so a
       ``pref:<scope>:<target>:<key>`` doesn't leak into the settle.

    Returns an empty list when the run dir is absent or no atom ids are
    found — the settle then records a no-op and writes nothing.
    """
    out: list[str] = []
    seen: set[str] = set()

    prefetch_dir = os.path.join(run_dir, "cn_prefetch")
    if os.path.isdir(prefetch_dir):
        try:
            names = os.listdir(prefetch_dir)
        except OSError:
            names = []
        for name in names:
            if not name.endswith(".md"):
                continue
            try:
                text = open(os.path.join(prefetch_dir, name), encoding="utf-8").read()
            except OSError:
                continue
            for aid in _CN_ATOM_ID_RE.findall(text):
                if aid not in seen:
                    seen.add(aid)
                    out.append(aid)

    learned_dir = os.path.join(run_dir, "learned")
    if os.path.isdir(learned_dir):
        try:
            names = os.listdir(learned_dir)
        except OSError:
            names = []
        for name in names:
            if not name.endswith(".json"):
                continue
            try:
                rec = json.load(open(os.path.join(learned_dir, name), encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(rec, dict):
                continue
            sources = rec.get("sources") or []
            if not isinstance(sources, list):
                continue
            for src in sources:
                if not isinstance(src, dict):
                    continue
                for key in ("atom_id", "id"):
                    val = src.get(key)
                    if isinstance(val, str) and _CN_ATOM_ID_RE.fullmatch(val):
                        if val not in seen:
                            seen.add(val)
                            out.append(val)

    return out


def _settle_cn_outcomes(run_dir: str, verdict: str) -> dict:
    """One settle pass at run-verdict time.

    Returns a small report dict for the run's own audit log. The settle is
    IDEMPOTENT: a second call reads ``cn-outcomes.json`` and posts nothing
    for atoms that already have an entry. It is also FORGIVING: CN-down,
    missing atom ids, and any unexpected exception are recorded as
    ``pending`` and never raised, so the verdict bytes stay untouched
    (byte-stability tests 8 / 11 enforce the verdict invariants; the
    settle writes a separate file and never edits ``verdict.json``).

    Mapping (run-level outcome → CN outcome):

    - ``"pass"``  → CN outcome ``"success"``  (run published)
    - ``"fail"``  → CN outcome ``"failure"``  (run rejected or rolled back)
    - ``"abstain"`` / ``"interrupted"`` / ``"parked"`` → no settle, no
      CN posts — the run is unproven and crediting / debiting the
      substrate would lie about what happened.

    The settle record (``<run_dir>/cn-outcomes.json``) carries one entry
    per atom the run was given::

        {
          "verdict": "pass" | "fail",
          "settled_at": <unix ts>,
          "atoms": {
            "cn-<hex>": {"outcome": "success" | "failure",
                          "result": {"status": "ok" | "pending" | "skipped",
                                      ...},
                          "settled_at": <unix ts>}
          }
        }

    Atomic write (tmp + ``os.replace``) so an interrupted settle never
    leaves a torn record the next call would have to interpret.
    """
    empty_report = {"settled": [], "pending": [], "skipped": []}
    if not (run_dir and os.path.isdir(run_dir)):
        return empty_report
    if verdict not in ("pass", "fail"):
        # abstain / interrupted / parked — no settle, no CN call
        return empty_report

    outcome_str = "success" if verdict == "pass" else "failure"
    atom_ids = _collect_cn_atom_ids(run_dir)
    if not atom_ids:
        return empty_report

    settle_path = os.path.join(run_dir, "cn-outcomes.json")
    record: dict = {"verdict": verdict, "settled_at": None, "atoms": {}}
    if os.path.isfile(settle_path):
        try:
            existing = json.load(open(settle_path, encoding="utf-8"))
            if isinstance(existing, dict):
                record = existing
                if not isinstance(record.get("atoms"), dict):
                    record["atoms"] = {}
        except (OSError, ValueError):
            record = {"verdict": verdict, "settled_at": None, "atoms": {}}

    pending_atoms = [a for a in atom_ids if a not in record["atoms"]]
    if not pending_atoms:
        # Idempotent — every atom the run was given is already in the
        # settle record. Mirror the verdict in case the prior settle ran
        # under a different verdict (e.g. crash + retry that landed on a
        # "pass" verdict after a first "fail" attempt).
        record["verdict"] = verdict
        try:
            tmp = settle_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(record, f, ensure_ascii=False, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, settle_path)
        except OSError:
            pass
        return empty_report

    try:
        from mini_ork import cn_client as _cn
        result = _cn.settle_outcome_batch(outcome_str, pending_atoms)
    except Exception as exc:  # noqa: BLE001 — settle never raises
        result = {"status": "pending", "reason": f"unexpected:{type(exc).__name__}"}

    now = int(time.time())
    for aid in pending_atoms:
        record["atoms"][aid] = {
            "outcome": outcome_str,
            "result": result,
            "settled_at": now,
        }
    record["verdict"] = verdict
    record["settled_at"] = now

    try:
        tmp = settle_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(record, f, ensure_ascii=False, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, settle_path)
    except OSError:
        # Atomic write failed (disk full, EROFS, …). Verdict bytes are
        # untouched; the operator can re-run to retry the settle.
        pass

    # Bucket the result for the caller; "ok" / "pending" / "skipped" match
    # the cn_client.settle_outcome_batch shape so the audit log has the
    # same labels a CN call would.
    bucket = {a: "pending" for a in pending_atoms}
    if isinstance(result, dict) and result.get("status") == "ok":
        bucket = {a: "settled" for a in pending_atoms}
    elif isinstance(result, dict) and result.get("status") == "skipped":
        bucket = {a: "skipped" for a in pending_atoms}
    report = {"settled": [], "pending": [], "skipped": []}
    for a, label in bucket.items():
        report[label].append(a)
    return report


def _stamp_verdict_execution(verdict_path, execution):
    """Record which execution wrote ``verdict_path`` (sidecar, bytes untouched).

    ``verdict.json``'s four-key shape is byte-stable (tests 8 / 11 pin it), so the
    token that makes the write-once rule per-execution lives beside it. Failure to
    write it is not a reason to lose the verdict: the next execution then treats
    the record as its own predecessor's and overwrites it, which is the older,
    noisier behaviour — never a lost result.
    """
    if not execution:
        return
    try:
        with open(verdict_path + ".execution", "w", encoding="utf-8") as handle:
            handle.write(execution + "\n")
    except OSError:
        pass


def _emit_run_verdict(run_dir, fail_count, dispatched, *, dry_run=False, task_class="",
                      recovery=False, execution=""):
    # A rehearsal must not occupy the run's own record. A nested lifecycle that
    # inherits MINI_ORK_RUN_ID shares the run dir; when the rehearsal wrote
    # verdict.json first, this guard skipped the live run and the run dir kept a
    # rehearsal of a different workflow as its outcome.
    if not (run_dir and os.path.isdir(run_dir)):
        return
    panel = os.path.join(run_dir, "panel-verdict.json")
    # A real panel gate owns the run verdict; the advisory rubric's score file
    # (same name) does not.
    if not dry_run and os.path.isfile(panel) and not is_rubric_prescreen(panel):
        return
    # An abstention is neither a pass nor a failure: a verifier could not run its
    # tool, so the run is unproven (§failure_kind, audit 2026-10-11). A real
    # failure outranks it — that run IS failed. `dry_run` keeps today's bytes.
    abstained = _levels.abstained_kinds(run_dir) if (run_dir and not dry_run) else []
    # A publisher refusal (publish-truth, verified-diff pin, level-vector
    # abstain) sets the run row to ``failed`` and leaves ``publish-abstain.json``
    # behind, but returns rc 0 by contract so no rollback discards the edit. The
    # dispatcher therefore counts no failure, and before this check the writer
    # stamped ``pass`` on a run that shipped nothing. The marker is removed when
    # a later publish succeeds, so it is a live signal, not a tombstone.
    publish_abstained = bool(
        run_dir and not dry_run
        and os.path.isfile(os.path.join(run_dir, "publish-abstain.json"))
    )
    if fail_count > 0:
        verdict = "fail"
    elif abstained or publish_abstained:
        verdict = "abstain"
    else:
        verdict = "pass"
    verdict_path = os.path.join(
        run_dir, "verdict.dryrun.json" if dry_run else "verdict.json")
    recipe_fail_reason = ""
    if os.path.isfile(verdict_path):
        try:
            existing = json.load(open(verdict_path, encoding="utf-8"))
        except Exception:
            existing = {}
        own_record = (isinstance(existing, dict)
                      and existing.get("source") == "execute@run-level")
        # The run-level record is write-once PER EXECUTION, not per run dir: a
        # nested lifecycle that inherited this run dir must not replace the live
        # run's outcome, but the SAME run executing again must be able to correct
        # it. Both are one file on disk, so a sidecar names the execution that
        # wrote the record; only that execution leaves it alone.
        #
        # Keying on "some execution already wrote here" instead outlived every
        # pass after the first: cycle `rsi-c1793838883` executed twice, the second
        # pass failed two nodes, and `verdict.json` stayed `pass/0` from 10
        # minutes earlier while `execute.log` said "2 node(s) failed" — so the run
        # was `error` with no artifact that named the failing node.
        #
        # A recovery execution IS that run continuing, so it refreshes the same
        # record instead of keeping the dead attempt's `fail` (RB-16).
        previous_execution = ""
        try:
            with open(verdict_path + ".execution", encoding="utf-8") as handle:
                previous_execution = handle.read().strip()
        except OSError:
            pass
        # No token (a rehearsal path, an embedder): behave exactly as before —
        # write-once per run dir.
        if own_record and not recovery and (not execution or execution == previous_execution):
            return
        if isinstance(existing, dict) and existing.get("pass") is False and not dry_run:
            # RB-02 layer 4: a recipe's own verdict.json says the run failed.
            # `fail_count` only counts node failures, so it reads 0 when every
            # node exited cleanly while the recipe's evidence says pass: false
            # (7 published runs carried exactly that contradiction). The
            # recipe's evidence outranks the executor's bookkeeping.
            verdict = "fail"
            recipe_fail_reason = "recipe verdict.json pass=false"
        if not dry_run and not own_record:
            # A recipe may own verdict.json as a detailed deliverable. Keep that
            # evidence intact and put executor bookkeeping beside it.
            verdict_path = os.path.join(run_dir, "run-verdict.json")
    # Level-vector stamp (MO_LEVEL_VECTOR=1, live only): append the five report
    # keys after the four byte-stable pairs. Knob off or dry_run keep today's
    # bytes (the byte-stability invariant tests 8 / 11 enforce).
    if _levels.enabled() and not dry_run:
        report = _levels.level_report(run_dir, task_class)
        payload = {
            "verdict": verdict,
            "failed_nodes": fail_count,
            "dispatched": dispatched,
            "source": "execute@run-level",
        }
        payload.update(report)
        # Appended AFTER the four byte-stable pairs, and only when a run actually
        # abstained, so the no-abstention bytes are unchanged.
        if abstained:
            payload["failure_kinds"] = abstained
        # A withheld publish is tracked separately: ``failure_kinds`` names the
        # verifier TOOLCHAIN kinds (``abstained_kinds`` reads it back and drops
        # anything outside ``FAILURE_KINDS``), so "publish" in that list is a
        # kind the field cannot represent and a consumer could never validate.
        if publish_abstained:
            payload["publish_withheld"] = True
        # Same byte-stability rule: only a recipe-forced fail carries a reason.
        if recipe_fail_reason:
            payload["reason"] = recipe_fail_reason
        try:
            open(verdict_path, "w").write(
                json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n")
        except OSError:
            return
        _stamp_verdict_execution(verdict_path, execution)
        print(f"  [verdict] run-level {os.path.basename(verdict_path)}: {verdict} "
              f"(failed_nodes={fail_count}) levels_ok={str(report['levels_ok']).lower()}")
        # Settle CN outcomes after the verdict bytes are on disk. A parked /
        # interrupted run never reaches here, so the settle's "no atoms
        # when abstain" branch is the only path that fires on an abstained
        # verdict. CN-down leaves the verdict bytes untouched (settle
        # writes a separate ``cn-outcomes.json``).
        _settle_cn_outcomes(run_dir, verdict)
        return
    try:
        if recipe_fail_reason:
            line = ('{"verdict":"%s","failed_nodes":%d,"dispatched":%d,'
                    '"source":"execute@run-level","reason":%s}\n'
                    % (verdict, fail_count, dispatched,
                       json.dumps(recipe_fail_reason)))
        else:
            # The four-key shape is byte-stable (tests 8 / 11 pin it).
            line = ('{"verdict":"%s","failed_nodes":%d,"dispatched":%d,'
                    '"source":"execute@run-level"}\n'
                    % (verdict, fail_count, dispatched))
        open(verdict_path, "w").write(line)
    except OSError:
        return
    _stamp_verdict_execution(verdict_path, execution)
    print(f"  [verdict] run-level {os.path.basename(verdict_path)}: {verdict} "
          f"(failed_nodes={fail_count})")
    # Settle CN outcomes after the verdict bytes are on disk (byte-stable
    # branch). Same contract as the level-vector branch above — verdict
    # bytes first, settle second, never the reverse.
    _settle_cn_outcomes(run_dir, verdict)


def _max_parallel() -> int:
    """Return the bounded worker count (Bash default: 4, minimum: 1)."""
    try:
        return max(1, int(os.environ.get("MINI_ORK_MAX_PARALLEL", "4")))
    except ValueError:
        return 4


def _recipe_root(root: str) -> str:
    """Base dir for recipe assets (register.py, workflow, artifact_contract).

    main.py threads MINI_ORK_RECIPE_ROOT when it resolves a recipe against the
    MINI_ORK_HOME overlay (a consumer symlinks a private recipe there while
    MINI_ORK_ROOT points at the primary checkout). Honor it so every recipe-
    asset read in this module matches where the recipe was found; absent (dev
    checkouts), fall back to root unchanged.
    """
    return os.environ.get("MINI_ORK_RECIPE_ROOT") or root


def _bootstrap_recipe_register(root, recipe: str) -> None:
    """Fire a recipe's optional ``register.py`` side effects in THIS process.

    A recipe may ship ``recipes/<recipe>/register.py`` to self-register artifact
    transforms and implementer submodes (e.g. goal-loop's ``goal_state_eval`` /
    ``goal_sweep_plan``). Those registrations live in per-process module globals
    (``mini_ork.workflow.transforms._TRANSFORMS``), so EVERY process that
    compiles or executes the workflow must load them — not just the parent.
    macOS ``ProcessPoolExecutor`` children are ``spawn``-ed with a fresh import
    state, so a register loaded only in ``execute.main`` is invisible to the
    child running a ``type:transform`` node, which then dies with "unknown
    artifact transform". Hence this is called BOTH in ``main`` and in
    ``_isolated_dispatch_worker``.

    Guarded on a real recipe directory so pure custom-workflow runs stay a
    no-op; ``load_recipe_register`` itself is a no-op when ``register.py`` is
    absent and is idempotent per process. A load error propagates as
    ``RecipeRegisterError``.
    """
    rbase = _recipe_root(root)
    if recipe and os.path.isdir(os.path.join(rbase, "recipes", recipe)):
        from pathlib import Path as _Path

        from mini_ork.cli.recipe_register import load_recipe_register

        load_recipe_register(_Path(os.path.join(rbase, "recipes", recipe)))


def _isolated_dispatch_worker(payload):
    """Run one native node in a process-isolated environment.

    Provider routing mutates process environment variables, so live concurrent
    nodes cannot safely share threads. The worker recreates best-effort trace
    and checkpoint writers locally and returns captured output to the parent.
    """
    (field, root, run_dir, plan_path, task_class, db, run_id,
     recipe, workflow) = payload
    # Spawned pool child: re-run the recipe register bootstrap here or a
    # type:transform node cannot resolve its recipe-local transform.
    _bootstrap_recipe_register(root, recipe)
    stdout = io.StringIO()
    stderr = io.StringIO()
    try:
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc, finish_reason = dispatch_node(
                field,
                root=root,
                run_dir=run_dir,
                plan_path=plan_path,
                task_class=task_class,
                db=db,
                run_id=run_id,
                dispatch_fn=_default_llm_dispatch(root),
                recipe=recipe,
                workflow=workflow,
                trace_fn=_make_trace_fn(task_class, db, run_id),
                checkpoint_fn=_make_checkpoint_fn(
                    db, run_id, run_dir, recipe, task_class
                ),
            )
    except Exception as exc:
        rc, finish_reason = 1, "error"
        # The worker runs in a child process, so the traceback cannot cross the
        # pool boundary as a live object — capture it as a string HERE, where the
        # frames still exist, or the failing frame is lost and the crash is
        # undiagnosable from the parent's stderr.
        stderr.write(f"native parallel worker failed: {exc}\n")
        stderr.write(traceback.format_exc())
    return rc, finish_reason, stdout.getvalue(), stderr.getvalue()


def _is_interactive(field) -> bool:
    """Is this node dispatched on a person's behalf, not the batch's?

    ``MO_INTERACTIVE=1`` marks a whole invocation (``mini-ork recover`` sets
    it); ``MO_INTERACTIVE_NODES=a,b`` marks individual nodes so a mixed batch
    can carry one. Both are read at dispatch time, so a wrapper can add the
    marker to one batch without changing the executor.
    """
    if os.environ.get("MO_INTERACTIVE") == "1":
        return True
    names = {n.strip() for n in (os.environ.get("MO_INTERACTIVE_NODES") or "").split(",")
             if n.strip()}
    return field[0] in names


def _plan_batch(fields) -> tuple[list[int], int]:
    """``(dispatch order, worker count)`` for one batch.

    Person-initiated nodes go to the front and buy ONE extra worker beyond
    ``MINI_ORK_MAX_PARALLEL``. A full batch of four must not make a human who
    just asked for a rerun wait behind it. The extra slot is per batch, not a
    global semaphore: nothing here can see another process's workers, and a
    claim that it did would be a promise this code cannot keep.
    """
    interactive = [index for index, field in enumerate(fields) if _is_interactive(field)]
    if not interactive:
        return list(range(len(fields))), min(_max_parallel(), len(fields))
    rest = [index for index in range(len(fields)) if index not in set(interactive)]
    return interactive + rest, min(_max_parallel() + 1, len(fields))


def _run_parallel_batch(
    fields,
    *,
    root,
    run_dir,
    plan_path,
    task_class,
    db,
    run_id,
    recipe,
    workflow,
):
    """Dispatch a bounded batch and return each node's outcome in field order."""
    if not fields:
        return []
    order, workers = _plan_batch(fields)
    payloads = [
        (fields[index], root, run_dir, plan_path, task_class, db, run_id, recipe, workflow)
        for index in order
    ]
    try:
        with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(_isolated_dispatch_worker, payloads))
    except Exception as exc:
        print(f"  [warn] parallel worker pool unavailable; falling back to serial: {exc}",
              file=sys.stderr)
        results = [_isolated_dispatch_worker(payload) for payload in payloads]
    # `pool.map` returns in submission order, which is `order`, not field order.
    # Put each outcome back where its field was: every consumer downstream
    # (failure counting, revise rounds, the run-level verdict) pairs outcomes
    # with fields positionally.
    by_index = {index: result for index, result in zip(order, results)}
    outcomes = []
    for index, field in enumerate(fields):
        (rc, finish_reason, out, err) = by_index[index]
        sys.stdout.write(out)
        sys.stderr.write(err)
        outcomes.append((field, rc, finish_reason))
    return outcomes


_USAGE = (
    "Usage: mini-ork execute [<plan.json>] [--node-type <type>] "
    "[--dispatch-mode <mode>] [--dry-run]\n"
    "                       [--from-node <id>] [--recovery] [--repair-budget <usd>]\n\n"
    "Dispatch plan steps to node-type handlers.\n\n"
    "Node types: planner | researcher | transform | implementer | reviewer | verifier |\n"
    "            reflector | publisher | rollback\n\n"
    "Dispatch modes: serial | parallel | partitioned | speculative\n\n"
    "Options:\n"
    "  --node-type <type>        Execute only nodes of this type (filter)\n"
    "  --dispatch-mode <mode>    Override workflow dispatch mode\n"
    "  --dry-run                 Print what would be dispatched; no LLM calls\n"
    "  --from-node <id>          Enter the loop at this node (recovery)\n"
    "  --recovery                Same as --from-node + closure filter\n"
    "                            (set by `mini-ork recover`; honors\n"
    "                            MINI_ORK_RECOVERY_CLOSURE env var)\n"
    "  --repair-budget <usd>     Bound the recovery cost ceiling\n"
    "                            (strategy=repair). Without it, the\n"
    "                            default is $5.00 (env MO_REPAIR_BUDGET_USD)\n"
    "  --help                    Show this help\n")


@dataclass(frozen=True)
class ExecuteArgs:
    """Parsed `mini-ork execute` argv (defaults honor the env contract)."""

    dry_run: bool
    filter_node_type: str
    dispatch_mode_override: str
    plan_path: str
    from_node: str
    recovery_active: bool
    repair_budget: str
    interactive: bool


def _parse_execute_argv(argv: list[str]) -> tuple[ExecuteArgs | None, int]:
    """Parse execute argv. Returns (args, 0) on success, (None, 0) after
    --help, (None, 2) on a usage error (stderr already written)."""
    dry_run = os.environ.get("MINI_ORK_DRY_RUN", "0") == "1"
    filter_node_type = ""
    dispatch_mode_override = ""
    plan_path = os.environ.get("MINI_ORK_PLAN_PATH", "")
    # An explicit positional plan beats an inherited one (RB-03): a repair
    # spawned from `mini-ork run` inherits MINI_ORK_PLAN_PATH yet also passes
    # the plan positionally, and the env-seeded value used to make that argv a
    # usage error. Track the positional separately so a second one still errors.
    positional_plan: str | None = None
    from_node = ""
    recovery_active = False
    repair_budget = ""
    interactive = os.environ.get("MO_INTERACTIVE", "0") == "1"
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--help", "-h"):
            sys.stdout.write(_USAGE)
            return None, 0
        elif a == "--dry-run":
            dry_run = True; i += 1
        elif a == "--node-type":
            filter_node_type = argv[i + 1]; i += 2
        elif a == "--dispatch-mode":
            dispatch_mode_override = argv[i + 1]; i += 2
        elif a == "--from-node":
            if i + 1 >= len(argv):
                sys.stderr.write("--from-node requires <id>\n"); return None, 2
            from_node = argv[i + 1]; i += 2
        elif a.startswith("--from-node="):
            from_node = a.split("=", 1)[1].strip(); i += 1
        elif a == "--recovery":
            recovery_active = True; i += 1
        elif a == "--interactive":
            interactive = True; i += 1
        elif a == "--repair-budget":
            if i + 1 >= len(argv):
                sys.stderr.write("--repair-budget requires <usd>\n"); return None, 2
            repair_budget = argv[i + 1]; i += 2
        elif a.startswith("--repair-budget="):
            repair_budget = a.split("=", 1)[1].strip(); i += 1
        elif a.startswith("-"):
            sys.stderr.write(f"Unknown flag: {a}. Try --help\n"); return None, 2
        else:
            if positional_plan is None:
                positional_plan = a; i += 1
            else:
                sys.stderr.write(f"Unexpected argument: {a}\n"); return None, 2
    if positional_plan is not None:
        plan_path = positional_plan
    return ExecuteArgs(dry_run, filter_node_type, dispatch_mode_override,
                       plan_path, from_node, recovery_active, repair_budget,
                       interactive), 0


def _resolve_plan_path(plan_path: str, home: str, *, from_node: str,
                       recovery_active: bool) -> tuple[str, int]:
    """Resolve plan path (bash :957-973): empty → newest plan.json in
    $MINI_ORK_HOME/runs, then REQUIRE it. A missing or nonexistent plan must
    exit 2 with a message, not a Python traceback (nodes_from_plan would
    open('') / a bad path). bash requires a plan even in workflow mode (it's
    used for run_dir / task_run_id / plan_content)."""
    if not plan_path:
        # Prefer THIS run's own plan, whatever the recipe named it. The walk
        # below spans every run in the home, so a run with no ``plan.json`` of
        # its own adopts whichever OTHER run finished last -- typically a child.
        # That child's artifact contract then expands against THIS run's
        # ``MINI_ORK_RUN_DIR``: epic-runner's ``epic_verifier`` borrowed its
        # child's framework-edit plan and false-failed the hollow-run guard for
        # a ``framework-edit.diff`` the parent never writes
        # (run-1791785967-43108, 2026-10-12). Borrowing a stranger's plan is
        # never right, so a run we can name resolves its own plan or none.
        run_dir = os.environ.get("MINI_ORK_RUN_DIR", "")
        if run_dir:
            from mini_ork.cli.plan import plan_artifact  # noqa: PLC0415 -- lazy: plan.py imports execute
            own = plan_artifact(run_dir)
        else:
            own = None
        if own is not None:
            plan_path = str(own)
        elif not run_dir:
            newest, newest_mtime = "", -1.0
            for dirpath, _dirs, files in os.walk(os.path.join(home, "runs")):
                if "plan.json" in files:
                    p = os.path.join(dirpath, "plan.json")
                    try:
                        m = os.path.getmtime(p)
                    except OSError:
                        continue
                    if m > newest_mtime:
                        newest, newest_mtime = p, m
            plan_path = newest
    # E2 recovery: a from-workflow recovery derives node_ids from MINI_ORK_WORKFLOW
    # and its run_dir from MINI_ORK_RUN_DIR, so it does NOT require a plan.json — the
    # original plan may be gone, or recovery may be driven purely from the workflow +
    # E1 checkpoints. Only require a plan for a normal, non-recovery run.
    _wf_env = os.environ.get("MINI_ORK_WORKFLOW", "")
    _recovery_ctx = bool(
        from_node
        or os.environ.get("MINI_ORK_RECOVERY_CLOSURE", "").strip()
        or os.environ.get("MINI_ORK_RECOVERY_FROM", "").strip()
        or recovery_active
    )
    _recovery_no_plan = (
        not plan_path and _recovery_ctx and bool(_wf_env) and os.path.isfile(_wf_env)
    )
    if not plan_path and not _recovery_no_plan:
        sys.stderr.write("No plan.json found. Run: mini-ork plan <kickoff.md>\n")
        return "", 2
    if plan_path and not os.path.isfile(plan_path):
        sys.stderr.write(f"plan not found: {plan_path}\n")
        return "", 2
    return plan_path, 0


def _apply_recovery_filter(node_ids: list[str], *, from_node: str,
                           recovery_active: bool, repair_budget: str,
                           workflow: str) -> tuple[list[str], int]:
    """E2 recovery-context filter: restrict the dispatch set to the closure
    computed by `mini-ork recover` (or every node downstream of --from-node).
    Ancestors of the closure root are SKIPPED — they have valid E1
    checkpoints, so dispatching them again would burn LLM calls for nothing.
    CLI flags take precedence over the env vars; both produce the same filter
    shape. Returns (filtered node_ids, 0) or (node_ids, 2) on a usage error."""
    closure_env = os.environ.get("MINI_ORK_RECOVERY_CLOSURE", "").strip()
    closure_from_env = os.environ.get("MINI_ORK_RECOVERY_FROM", "").strip()
    if recovery_active and not closure_env and not closure_from_env and not from_node:
        # Operator passed --recovery with no plan context: refuse rather
        # than silently run the whole DAG. This is the "drop into recovery
        # mode but the planner hasn't computed a plan" footgun.
        sys.stderr.write(
            "execute: --recovery requires MINI_ORK_RECOVERY_FROM or "
            "--from-node (use `mini-ork recover <run_id>` to compute the plan)\n"
        )
        return node_ids, 2
    effective_from = from_node or closure_from_env
    effective_closure = (
        set(closure_env.split()) if closure_env else set()
    )
    if not (effective_from or effective_closure):
        return node_ids, 0
    # Repair-budget wiring: surface the budget as MO_REPAIR_BUDGET_USD
    # so the cost_pause seam (or any future cost-aware router) can
    # honor it without depending on a new env contract.
    if repair_budget:
        try:
            v = float(repair_budget)
            if v > 0:
                publish_env({"MO_REPAIR_BUDGET_USD": f"{v:.2f}"})
        except ValueError:
            sys.stderr.write(
                f"execute: --repair-budget must be a positive number, got {repair_budget!r}\n"
            )
            return node_ids, 2
    if not effective_closure and effective_from:
        # Operator override only (--from-node, no closure set): trust
        # the operator and include every node downstream of from_node.
        # Use the planner's DAG loader so the semantics stay identical
        # to `mini-ork recover` (edges, escalates_to exclusion).
        from mini_ork.recovery.planner import load_dag
        dag = load_dag(workflow)
        effective_closure = dag.descendants(effective_from)
    # Filter by name; node_ids entries are SEP-joined strings, the format
    # _resolve_dispatch_mode and the dispatch loop both consume.
    before_count = len(node_ids)
    node_ids = [
        e for e in node_ids
        if e.split(_SEP, 1)[0] in effective_closure
    ]
    if not node_ids:
        # An empty dispatch set is not a clean run. It is a recovery whose
        # closure matched no node in the plan — a ``--from-node`` typo, a stale
        # ``MINI_ORK_RECOVERY_CLOSURE``, or a closure computed against a changed
        # workflow (``dag.descendants(unknown_root)`` returns ``{root}``, the
        # name filter then drops every node). Without this guard the loop
        # dispatches nothing, ``fail_count`` stays 0, and ``_emit_run_verdict``
        # finalizes the run as ``pass``/published with rc 0: a green run that
        # did no work, the silent-green failure recovery exists to prevent.
        sys.stderr.write(
            f"execute: recovery closure ({len(effective_closure)} node name(s), "
            f"from_node={effective_from or '<unset>'}) matched none of this "
            f"plan's {before_count} node(s) — refusing to dispatch an empty run "
            "(check --from-node / MINI_ORK_RECOVERY_CLOSURE)\n"
        )
        return node_ids, 2
    # Mark the run as a recovery dispatch so downstream trace / cost
    # seams can stamp the metadata without re-deriving the closure.
    publish_env({"MINI_ORK_RECOVERY_ACTIVE": "1"})
    if effective_from:
        publish_env({"MINI_ORK_RECOVERY_FROM": effective_from})
    print(
        f"    recovery: from_node={effective_from or '<unset>'} "
        f"closure={len(node_ids)}/{before_count} nodes"
    )
    return node_ids, 0


def _maybe_triage_failed_run(db, run_id, home, root) -> None:
    """Attribute a failed run and queue a fix — off unless ``MO_FAILURE_TRIAGE=1``.

    Best-effort by contract: triage reads ``run_events`` and may write a bug row,
    but it must never raise into the run that just failed, so every failure here
    is logged and swallowed. Promotion of the bug to a schedulable
    ``framework-edit`` epic is a second, independent opt-in
    (``MO_FAILURE_TRIAGE_PROMOTE=1``): emitting is safe, spending budget is not.
    """
    if not run_id or context_env("MO_FAILURE_TRIAGE", "") != "1":
        return
    # Single-owner rule for the terminal-failure trigger: when the in-run
    # auto-repair loop owns the failure (MO_AUTO_REPAIR=1), it calls triage
    # itself on give-up, so this hook stands down — two owners would promote a
    # duplicate fix epic for one failure. Opt-in: unset/0 keeps today's
    # behavior (my triage fires), so nothing changes until auto-repair ships.
    if context_env("MO_AUTO_REPAIR", "0") == "1":
        return
    try:
        from mini_ork.triage.failures import triage_run

        triage_run(
            run_id,
            home=home,
            db=db,
            root=root,
            promote=context_env("MO_FAILURE_TRIAGE_PROMOTE", "") == "1",
        )
    except Exception:  # noqa: BLE001 — triage must never fail a run
        sys.stderr.write(
            f"execute: failure triage raised for {run_id}:\n{traceback.format_exc()}"
        )


def _resolve_task_class(plan_path: str, run_id: str, db: str) -> str:
    """The run's task class, resolved defensively for every entry point.

    Order (kickoff recover-task-class §2): ``plan.json`` → the
    ``MINI_ORK_TASK_CLASS`` env → ``<run_dir>/run_profile.json`` → the
    ``task_runs`` row → ``"generic"``. The run dir is the plan's directory.

    Read-only and fail-soft: an unreadable or empty source is skipped, never
    raised. Extracted from ``main`` so the chain is unit-testable.
    """
    # 1. plan.json — the plan's own class wins outright when it names one.
    if plan_path:
        try:
            with open(plan_path, encoding="utf-8") as handle:
                plan_class = str((json.load(handle) or {}).get("task_class") or "").strip()
        except (OSError, ValueError, TypeError):
            plan_class = ""
        if plan_class:
            return plan_class

    # 2. the run-identity env (an explicit launcher/operator value).
    env_class = context_env("MINI_ORK_TASK_CLASS").strip()
    if env_class:
        return env_class

    # 3. run_profile.json — the profiler's verdict, sitting next to the plan.
    if plan_path:
        try:
            with open(os.path.join(os.path.dirname(plan_path), "run_profile.json"),
                      encoding="utf-8") as handle:
                profile_class = str((json.load(handle) or {}).get("task_class") or "").strip()
        except (OSError, ValueError, TypeError):
            profile_class = ""
        if profile_class:
            return profile_class

    # 4. the ledger row — what actually ran — when the DB and run id are known.
    if db and run_id:
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                row = con.execute(
                    "SELECT task_class FROM task_runs WHERE id = ?", (run_id,)).fetchone()
            finally:
                con.close()
            row_class = str(row[0] or "").strip() if row else ""
        except sqlite3.Error:
            row_class = ""
        if row_class:
            return row_class

    # 5. the documented default (matches RunContext.task_class_or_default).
    return "generic"


# Node types whose handlers publish no node_checkpoints row on success
# (execute_handlers: verifier, publisher, rollback, eval, reflector). The review
# gate needs that row to park, so these cannot carry a review_after_nodes pause.
_NON_CHECKPOINTING_NODE_TYPES = frozenset(
    {"verifier", "publisher", "rollback", "eval", "reflector"})


def _declared_review_nodes(workflow_path, node_names, environ) -> tuple[tuple[str, ...], str]:
    """``(after_nodes_to_publish, message)`` for a workflow's ``review_after_nodes``.

    ``()`` when the workflow declares none, or when ``MO_REVIEW_RECIPE_NODES=0``
    (the message says so). A declared name that is not a node of this workflow
    raises ``ValueError`` (zero-fallback: a typo must not silently drop the
    pause). Otherwise the result is the review policy's current ``after_nodes``
    (``load_policy(env=environ)``, so env and ``review.yaml`` still count),
    followed by the declared nodes, de-duplicated, order preserved.
    """
    import yaml

    try:
        with open(workflow_path, encoding="utf-8") as handle:
            document = yaml.safe_load(handle) or {}
    except OSError as exc:
        raise ValueError(f"cannot read workflow at {workflow_path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ValueError(f"workflow at {workflow_path} is not valid YAML: {exc}") from exc
    if not isinstance(document, dict):
        raise ValueError(f"workflow at {workflow_path} must be a mapping")

    declared = document.get("review_after_nodes")
    if declared is None:
        declared = []
    elif not isinstance(declared, list):
        raise ValueError(
            "review_after_nodes must be a list of node names, got "
            f"{type(declared).__name__}")
    for name in declared:
        if not isinstance(name, str) or not name.strip():
            raise ValueError(
                f"review_after_nodes entries must be non-empty strings, got {name!r}")
        if name not in node_names:
            raise ValueError(
                f"review_after_nodes names a node not in this workflow: {name!r}")
        # ``node_names`` may map name -> node type. The review gate parks a run
        # only after a node that published a node_checkpoints success row, and
        # these handlers publish none, so a pause declared after one would
        # silently never fire.
        node_type = node_names.get(name) if hasattr(node_names, "get") else None
        if node_type in _NON_CHECKPOINTING_NODE_TYPES:
            raise ValueError(
                f"review_after_nodes names {name!r}, a {node_type} node; {node_type} "
                "nodes record no checkpoint, so a review pause after it would never "
                "fire — pause after the node that produces what needs review")

    if not declared:
        return (), ""

    raw_knob = environ.get("MO_REVIEW_RECIPE_NODES")
    if raw_knob is not None and raw_knob.strip() == "0":
        return (), (
            "workflow review_after_nodes disabled by MO_REVIEW_RECIPE_NODES=0 "
            f"({', '.join(declared)})")

    from mini_ork.gates.review_policy import load_policy

    merged: list[str] = []
    for name in (*load_policy(env=environ).after_nodes, *declared):
        if name not in merged:
            merged.append(name)
    message = (
        f"{', '.join(declared)} (declared by the workflow; "
        "MO_REVIEW_RECIPE_NODES=0 disables)")
    return tuple(merged), message


_AUTHORSHIP_GATE_FILE = "authorship-separation-gate.json"


def _authorship_separation_gate(workflow_path, *, root, home, run_dir, db, run_id,
                                gate_mode) -> int | None:
    """I2a authorship-separation gate: ``2`` to refuse the run, ``None`` to proceed.

    Only called with ``gate_mode`` ``shadow`` or ``enforce`` (``off`` reads and
    writes nothing). The families are resolved from the agents config the
    dispatcher itself reads (run snapshot / home / root template + the
    per-user overlay), so the gate judges the lanes the nodes will be routed
    to. ``shadow`` records ``authorship-separation-gate.json`` and, when it
    would block, a task_runs note; it never refuses. An unreadable workflow or
    agents config is fatal under ``enforce`` (a gate that cannot look must not
    pass) and recorded under ``shadow``.
    """
    import yaml

    from mini_ork.dispatch.agents_config import lane_families
    from mini_ork.dispatch.llm_dispatch import _effective_lanes
    from mini_ork.verify import authorship_separation as _as
    from mini_ork.verify.probe_validity import record_note

    shadow = gate_mode == "shadow"
    try:
        with open(workflow_path, encoding="utf-8") as handle:
            document = yaml.safe_load(handle) or {}
        if not isinstance(document, dict):
            raise ValueError(f"workflow at {workflow_path} must be a mapping")
        lanes = _effective_lanes(root, home) or {}
        ok, reason, detail = _as.check_separation(document, lane_families({"lanes": lanes}))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        ok, reason, detail = False, f"authorship_separation_unreadable: {exc}", {}

    if shadow:
        report = {"mode": "shadow", "would_block": not ok, "reason": reason, **detail}
        with contextlib.suppress(OSError):
            with open(os.path.join(run_dir, _AUTHORSHIP_GATE_FILE), "w", encoding="utf-8") as fh:
                json.dump(report, fh, indent=1, default=str)
        if not ok:
            record_note(db, run_id, f"[shadow] authorship separation would block: {reason}")
        return None
    if not ok:
        sys.stderr.write(f"execute: authorship separation refused: {reason}\n")
        record_note(db, run_id, f"authorship_separation_refused: {reason}")
        return 2
    return None


def main(argv=None, *, root=None, dispatch_fn=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    root = root or os.environ.get("MINI_ORK_ROOT") or os.getcwd()
    RunContext(root=root).apply()

    args, rc = _parse_execute_argv(argv)
    if args is None:
        return rc
    dry_run = args.dry_run
    filter_node_type = args.filter_node_type
    # `--interactive` and `MO_INTERACTIVE=1` are one contract: the flag is just
    # the argv spelling, so publish it into the env every batch reads rather
    # than threading a second parameter through every dispatch path.
    if args.interactive:
        publish_env({"MO_INTERACTIVE": "1"})

    home = os.environ.get("MINI_ORK_HOME") or os.path.join(os.getcwd(), ".mini-ork")
    # Publish the documented DB default so _learned_block — which reads
    # os.environ["MINI_ORK_DB"] — lights up when only MINI_ORK_HOME was set
    # (e.g. execute invoked directly, bypassing the top-level dispatcher).
    # Never override an explicit operator value.
    if not context_env("MINI_ORK_DB"):
        apply_env_overrides({"MINI_ORK_DB": os.path.join(home, "state.db")})
    plan_path, rc = _resolve_plan_path(args.plan_path, home, from_node=args.from_node,
                                       recovery_active=args.recovery_active)
    if rc != 0:
        return rc

    workflow = os.environ.get("MINI_ORK_WORKFLOW", "")
    if not workflow and os.environ.get("MINI_ORK_RECIPE"):
        workflow = os.path.join(_recipe_root(root), "recipes",
                                os.environ["MINI_ORK_RECIPE"], "workflow.yaml")
    run_dir = (os.path.dirname(plan_path) if plan_path
               else (context_env("MINI_ORK_RUN_DIR") or "."))

    # Pre-dispatch execute gate (bash :1136-1203): refuse to dispatch a
    # needs_answers plan (exit 6). Needs a plan.json; a from-workflow recovery
    # has none → nothing to gate on, so skip it.
    if plan_path and _execute_gate_check(plan_path, run_dir, dry_run):
        return 6

    # NODE_IDS: workflow.yaml source wins; else plan.json.decomposition.
    if workflow and os.path.isfile(workflow):
        node_source = "workflow.yaml"
        node_ids = nodes_from_workflow(workflow)
    else:
        node_source = "plan.json.decomposition"
        node_ids = nodes_from_plan(plan_path, workflow)
    print(f"    nodes:    {len(node_ids)} (from {node_source})")

    node_ids, rc = _apply_recovery_filter(
        node_ids, from_node=args.from_node, recovery_active=args.recovery_active,
        repair_budget=args.repair_budget, workflow=workflow)
    if rc != 0:
        return rc

    dispatch_mode = _resolve_dispatch_mode(args.dispatch_mode_override, workflow)
    fields_list = [tuple((e.split(_SEP) + [""] * 8)[:8]) for e in node_ids]
    control_parents: dict[str, tuple[str, ...]] = {}
    # ``CompiledRetryEdge`` is backward-compatible with the legacy
    # ``(target, max_rounds)`` tuple shape (see recovery/dag.py). When the
    # ``condition:`` clause is absent the instance iterates as a 2-tuple so
    # the existing ``for source, (target, max_rounds) in retry_edges.items():``
    # pattern keeps working.
    retry_edges: dict[str, CompiledRetryEdge] = {}
    escalation_edges: dict[str, CompiledRetryEdge] = {}
    recursive_children: dict[str, tuple[str, ...]] = {}
    # Declared `recursion:` config, loaded once below when the workflow exists.
    # ``None`` means the recipe declared no block (or there is no workflow file):
    # its `escalates_to` edges stay inert and the declared budget does not apply.
    recursion = None
    # Imported unconditionally: the wave loop calls it on every wave, including
    # runs with no workflow file (where ``ever_passed`` simply never matters).
    # ``load_ever_passed`` / ``save_ever_passed`` persist that memory under
    # ``<run_dir>/revise/`` so a ``mini-ork recover`` inherits it (I8a).
    from mini_ork.workflow.recursion import (
        load_ever_passed,
        regressed_sources,
        save_ever_passed,
    )

    if workflow and os.path.isfile(workflow):
        from mini_ork.workflow import compile_workflow

        compiled = compile_workflow(workflow)
        control_parents = compiled.control_parents
        retry_edges = compiled.retry_edges
        escalation_edges = compiled.escalation_edges
        recursive_children = compiled.recursive_children

        # A recipe that declares a `recursion:` block owns its own loop caps.
        # Publish them so the driver honors the declaration instead of its own
        # hand-copied default. Recipes without a block publish nothing, so they
        # stay byte-identical to before this existed.
        from mini_ork.workflow.recursion import load_recursion_config

        recursion = load_recursion_config(workflow)
        if recursion is not None:
            publish_env({
                "MO_RECURSION_MAX_ITERATIONS": str(recursion.max_iterations),
                "MO_RECURSION_BUDGET_CAP_TOTAL_USD": f"{recursion.budget_cap_total_usd:.2f}",
            })

        # A recipe may declare its own operator-review pauses. Merge them into
        # the policy's ``after_nodes`` so the existing node-review machinery
        # parks the run there. A declared name that is not a node of this
        # workflow is a fatal setup error: silently dropping the pause would
        # defeat the gate the recipe asked for.
        try:
            review_nodes, review_message = _declared_review_nodes(
                workflow, {name: node.type for name, node in compiled.nodes.items()},
                os.environ)
        except ValueError as exc:
            sys.stderr.write(f"execute: workflow review_after_nodes: {exc}\n")
            return 2
        if review_nodes:
            publish_env({"MO_REVIEW_AFTER_NODES": ",".join(review_nodes)})
            sys.stderr.write(f"[review] pausing after: {review_message}\n")
        elif review_message:
            sys.stderr.write(f"[review] {review_message}\n")

        # I2a (MO_AUTHORSHIP_SEPARATION=shadow|1, default OFF): the probe
        # author's model family must differ from the implementer's. Runs before
        # any node is dispatched; `off` reads and writes nothing.
        from mini_ork.verify import authorship_separation

        try:
            separation_mode = authorship_separation.mode()
        except ValueError as exc:
            sys.stderr.write(f"execute: {exc}\n")
            return 2
        if separation_mode != "off":
            gate_ctx = RunContext.from_env()
            gate_rc = _authorship_separation_gate(
                workflow, root=root, home=home, run_dir=gate_ctx.run_dir or run_dir,
                db=gate_ctx.db_or_default(), run_id=gate_ctx.run_id,
                gate_mode=separation_mode)
            if gate_rc is not None:
                return gate_rc

    # One repair map for the round loop: a `retries` edge and an escalated
    # `escalates_to` edge mean the same thing to it -- send the findings back to
    # `target` and re-run from there. They stay separate maps on the compiled
    # workflow because they need different caps and target rules; here they
    # converge so every consumer downstream (the round loop, the orchestrator's
    # `has_retries_edge` signal) sees one view.
    repair_edges: dict[str, CompiledRetryEdge] = {**retry_edges, **escalation_edges}

    fail_count = 0
    abstain_count = 0
    pause_count = 0  # nodes that returned REVIEW_PAUSE_RC (awaiting human review)
    # RB-30: node_id -> finish reason, so a failed run records *why* in
    # task_runs.notes instead of leaving it NULL. A revise round that re-runs a
    # failed node drops its entry; a later failure re-adds it.
    failed_outcomes: dict[str, str] = {}
    out: list[str] = []
    if dry_run:
        # partitioned reorders by node_type group; others keep NODE_IDS order.
        if dispatch_mode == "partitioned":
            ordered = [f for nt in _NODE_TYPE_ORDER for f in fields_list if f[1] == nt]
        else:
            ordered = fields_list
        for f in ordered:
            _dry_dispatch_node(f, filter_node_type, fail_count, out)
        for line in out:
            print(line)
        dispatched = sum(1 for line in out if line.startswith("[dry-run] would dispatch"))
        _emit_run_verdict(run_dir, fail_count, dispatched, dry_run=True)
        print("")
        print("execute: all nodes complete")
        return 0

    # ── live per-node execution ──
    # dispatch_fn is the LLM seam (task_class, node_type, prompt) -> (rc, text);
    # defaults to the ported llm_dispatch. dispatch_node wires the ported helpers
    # (apply_impl_output, charge_node_cost, set_status, verdict gate) around it.
    # Task-class resolution (kickoff recover-task-class §2): plan.json → env →
    # run_profile.json → task_runs row → "generic". A recovered execute used to
    # run as "generic" (no plan class, no env), so the publisher evaluated the
    # wrong gate set; the run dir's profile / ledger row now supply the class.
    ctx = RunContext.from_env()
    db = ctx.db_or_default()
    run_id = ctx.run_id
    recipe = ctx.recipe
    task_class = _resolve_task_class(plan_path, run_id, db)
    # Recipe-local register.py bootstrap in the PARENT (serial/in-process
    # dispatch + compile_workflow above). The process-isolated path also
    # bootstraps inside each pool child (_isolated_dispatch_worker) — a spawned
    # child does not inherit this. See _bootstrap_recipe_register.
    _bootstrap_recipe_register(root, recipe)
    live_run_dir = ctx.run_dir or run_dir
    llm = dispatch_fn or _default_llm_dispatch(root)
    # F3: without a trace_fn the live path writes zero execution_traces rows and the
    # GRPO/reflect learning loop is inert. Wire the real writer (reward-stamped rows).
    trace_writer = _make_trace_fn(task_class, db, run_id)
    # F4 (durable-dag E1): parallel writer that publishes node_checkpoints
    # rows at every node success. The runtime seam (trace wrapper inside
    # dispatch_node) calls BOTH; absence of a node_checkpoints row after
    # a success means the writer failed best-effort and the runtime will
    # treat the node as not-reusable on the next attempt (design §4).
    checkpoint_writer = _make_checkpoint_fn(db, run_id, live_run_dir, recipe, task_class)
    # F4b (per-node git checkpoints, kickoff hr-node-ckpt-refs): one
    # ``_start`` ref per run, taken with ``overwrite=False`` so a resumed
    # run keeps its original baseline. Fail-open, gated on
    # ``MO_NODE_GIT_CKPT`` (default "1", "0" disables), lazy-imported so
    # the vcs module is never a hard dep of ``mini_ork.cli.execute``.
    if not dry_run:
        # The target worktree is resolved inside ``_node_git_ckpt`` —
        # passing the run dir (not a pre-resolved path) keeps the
        # resolution inside the fail-open wrapper, after the
        # ``MO_NODE_GIT_CKPT`` gate, and matches every other target
        # site in this file (kickoff hr-node-ckpt-refs round 2).
        _node_git_ckpt(live_run_dir, run_id, "_start", overwrite=False)
    selected = [f for f in fields_list if not filter_node_type or f[1] == filter_node_type]

    # Pre-run lane-health gate (kickoff lane-health-gate): check every lane
    # this run is about to dispatch against BEFORE we mark ``executing`` and
    # start the node loop. A starved lane used to burn budget and return zero
    # artifacts (provider 402 with no credit every node, etc.); refuse once
    # with a caller-actionable message naming lane → role → node plus the
    # ``recover --lane …`` fix. Sits AFTER the recovery filter and the
    # dry-run early return, and BEFORE ``set_status('executing')``, so it is
    # the single chokepoint for fresh ``run``, ``resume`` and ``recover``.
    # Tests that inject a custom ``dispatch_fn`` skip the gate: the test
    # owns the dispatch path, and a fake lane (e.g. ``"producer"`` in
    # ``test_failed_parent_blocks_dependent_node``) would otherwise trip
    # the gate's registry check. Production never passes ``dispatch_fn``,
    # so the gate fires for every real ``run``/``resume``/``recover``.
    if not dry_run and dispatch_fn is None:
        from mini_ork.cli import lane_preflight

        blocked = lane_preflight.enforce(
            selected,
            root=root, home=home, task_class=task_class,
            db=db, run_id=run_id, run_dir=live_run_dir,
        )
        if blocked:
            # The lifecycle scrapes these two stdout lines into
            # ``sink["blocked_reason"]`` and exits with the gate's rc.
            print(f"blocked_reason={blocked}")
            print("verdict=blocked")
            return lane_preflight.RC_BLOCKED

    set_status(db, run_id, "executing")

    # Remote-nodes-02 (D2): tear the run-scoped workspace session down on
    # SIGTERM / Ctrl-C too, not only via the run-level ``finally`` below. The
    # handlers chain to whatever was installed before, so a single SIGTERM still
    # terminates and Ctrl-C still raises KeyboardInterrupt — exactly as without
    # a session.
    if not dry_run and run_id:
        from mini_ork.runtime.workspace_session import install_teardown_signal_handlers

        install_teardown_signal_handlers(run_id)
        # The dispatcher pid kill_run signals (web/control.py reads it; nothing
        # had written it since the bash runtime was removed).
        try:
            with open(os.path.join(live_run_dir, ".pid"), "w", encoding="utf-8") as fh:
                fh.write(f"{os.getpid()}\n")
        except OSError:
            pass

    def _dispatch_serial(field):
        # D1: bash keeps FAIL_COUNT as a shell var visible to _mo_policy_route_lane's
        # trace_governed branch (:2014). Publish it so the port's policy_route_lane sees
        # the live prefix-failure count (else trace_governed never escalates).
        publish_env({"FAIL_COUNT": str(fail_count)})
        # The per-node isolation boundary lives ON dispatch_node
        # (_node_publish_boundary) so no caller can publish without it.
        return dispatch_node(field, root=root, run_dir=live_run_dir, plan_path=plan_path,
                                task_class=task_class, db=db, run_id=run_id,
                                dispatch_fn=llm, recipe=recipe, workflow=workflow,
                                trace_fn=trace_writer, checkpoint_fn=checkpoint_writer)

    def _parallel(batch):
        # Injected dispatchers stay in-process and serial for deterministic,
        # provider-free tests. Production's default dispatcher gets real,
        # process-isolated concurrency.
        if dispatch_fn is not None:
            outcomes = []
            for field in batch:
                rc, finish_reason = _dispatch_serial(field)
                outcomes.append((field, rc, finish_reason))
            return outcomes
        publish_env({"FAIL_COUNT": str(fail_count)})
        return _run_parallel_batch(
            batch,
            root=root,
            run_dir=live_run_dir,
            plan_path=plan_path,
            task_class=task_class,
            db=db,
            run_id=run_id,
            recipe=recipe,
            workflow=workflow,
        )

    rollback_fields = [field for field in selected if field[1] == "rollback"]
    work_fields = [field for field in selected if field[1] != "rollback"]

    def _count_failures(outcomes):
        # An abstention is not a failure: the tool could not run, so nothing
        # about the code was refuted (audit 2026-10-11).
        # A park is not a failure either: the run is awaiting a human, not a
        # broken tool or a wrong answer (kickoff hr-exec-park).
        return sum(1 for _field, rc, _finish_reason in outcomes
                   if rc != 0 and rc != _levels.ABSTAIN_RC and rc != REVIEW_PAUSE_RC)

    def _record_failures(outcomes):
        # RB-30: keep the node ids + finish reasons behind the fail-count so the
        # failed-run note names them (the count alone says nothing).
        for field, rc, finish_reason in outcomes:
            if rc != 0 and rc != _levels.ABSTAIN_RC and rc != REVIEW_PAUSE_RC:
                failed_outcomes[field[0]] = finish_reason or "failed"

    def _count_abstains(outcomes):
        return sum(1 for _field, rc, _finish_reason in outcomes
                   if rc == _levels.ABSTAIN_RC)

    def _count_pauses(outcomes):
        return sum(1 for _field, rc, _finish_reason in outcomes
                   if rc == REVIEW_PAUSE_RC)

    # Revise-loop cap read once per run: 0 (or negative) restores the legacy
    # block-descendants-and-rollback behaviour exactly.
    revise_rounds_cap = _revise_rounds_limit()
    # RB-18: set by the dependency-graph pass when the test gate's evidence says
    # the base already passes and the implementer changed nothing. ``main``
    # closes the run terminal ``not_needed`` instead of counting a failure.
    already_satisfied = False
    # I8a memory: node ids that finished rc 0 in an earlier wave, loaded from
    # ``<run_dir>/revise/ever-passed.json`` so a ``mini-ork recover`` (cost
    # pause, review pause, crash) does not forget what passed before the
    # restart. A corrupted record is fatal setup: silently starting empty
    # would disable the guard on exactly the resumed run that needs it.
    # Only a recipe that declares `recursion:` consults the guard, so only
    # such a run reads or writes the record (no stray revise/ for the rest).
    ever_passed: set[str] = set()
    if recursion is not None:
        try:
            ever_passed = load_ever_passed(live_run_dir)
        except ValueError as exc:
            sys.stderr.write(f"execute: revise/ever-passed.json: {exc}\n")
            return 2

    def _dispatch_dependency_graph():
        """Dispatch control/data dependencies in readiness waves.

        ``compile_workflow`` has already proven the graph acyclic. This runtime
        pass adds the missing operational half: a child starts only after every
        selected parent succeeded; failed parents block descendants without
        executing a publisher or consumer against partial state.
        """
        nonlocal fail_count, abstain_count, pause_count, already_satisfied, ever_passed
        pending = {field[0]: field for field in work_fields}
        statuses: dict[str, str] = {}
        order = {field[0]: index for index, field in enumerate(work_fields)}
        selected_ids = set(pending)
        fields_by_id = {field[0]: field for field in work_fields}
        # revise round bookkeeping: target node_id -> rounds already consumed.
        round_used: dict[str, int] = {}
        # Rounds-to-pass ledger (rev6 R5b): a recover process starts its
        # in-memory counter at 1, so number rows from the table's offset and a
        # recovered run continues its numbering instead of overwriting it.
        # Only `retries` edges are revise rounds; `escalates_to` targets are not.
        retry_targets = sorted({edge.target for edge in retry_edges.values()})
        if not dry_run and run_id:
            rr_base = {t: revise_rounds.next_round(db, run_id, t)
                       for t in retry_targets}
        else:
            rr_base: dict[str, int] = {}

        def _revise_run_cost():
            """Cumulative run spend, or None — a cost read never changes a run."""
            try:
                from mini_ork import cost_ledger as _cost_ledger  # noqa: PLC0415

                return _cost_ledger.run_cost(db, run_id)
            except Exception:  # noqa: BLE001 — bookkeeping must not raise
                return None

        # RB-18: the defect report is noted once per run, not once per wave.
        spec_defect_noted = False

        def _control_descendants(target: str) -> set[str]:
            """``target`` plus everything a re-run of it must redo.

            Control parents carry the forward graph. ``recursive_children``
            carries the recipe's loop back-edge (``replanner -> implementer``),
            which is excluded from control parents on purpose -- counting it
            forward would leave the implementer waiting on a replanner that
            only ever runs *after* it. Here the walk is backwards from a repair
            entry point, so following it is exactly right: it is what carries a
            reset past the escalation target into the loop body.
            """
            descendants = {target}
            frontier = [target]
            while frontier:
                current = frontier.pop()
                for node_id, field in fields_by_id.items():
                    if node_id in descendants:
                        continue
                    if current in control_parents.get(node_id, ()) \
                            or node_id in recursive_children.get(current, ()):
                        descendants.add(node_id)
                        frontier.append(node_id)
            return descendants

        # ── per-run orchestrator: wired, or merely enabled? ────────────────
        # The layer is default-on, but it is *wired* only on this
        # dependency-graph path — the other ``_parallel`` call sites stay
        # unwired. ``enabled()`` alone therefore cannot tell the run page
        # whether this run could actually be acted on, and the page read
        # "armed" for both. Emit one ``orchestrator.armed`` receipt the moment
        # the engine commits to this path, so "armed and quiet" becomes a fact
        # the page reads back rather than an assumption it makes.
        try:
            from mini_ork.orchestration.runner_orchestrator import enabled as _orch_enabled
        except Exception:
            _orch_enabled = lambda: False  # noqa: E731
        orch_on = _orch_enabled()
        if orch_on:
            _emit_orchestrator_armed(db, run_id)

        while pending:
            # Propagate terminal parent states (failed / blocked / abstained /
            # paused) to a fixpoint before any downstream decision. A single
            # pass only reaches the *children* of already-terminal nodes: a
            # node classified "abstained" (or blocked) this pass changes the
            # status its own children read, which the next pass must see.
            # Without the repeat, grandchildren keep a pending parent, fail the
            # ``all(... == "success")`` readiness test, and land in the
            # defensive "unresolved workflow parents" branch below — counted as
            # failures even though every real blocker abstained.
            #
            # Termination: every pass with a non-empty ``blocked`` pops each of
            # those nodes from ``pending``, so the set strictly shrinks; a pass
            # that classifies nothing ends the loop.
            #
            # The pause drain *owns* everything once a pause has been seen: stop
            # repeating the moment ``pause_count > 0``. A paused parent must be
            # drained as paused, not re-classified by a later pass — otherwise a
            # node with one abstained and one paused parent is counted as
            # ``blocked by failed parent(s)`` (fail_count++) even though no node
            # failed, and the edit is rolled back while a human review is still
            # pending. Once a pause exists, one pass then the drain below is the
            # old, correct behaviour; the fixpoint still applies to
            # abstain/fail-only runs where no pause is ever recorded.
            while True:
                blocked = []
                for node_id in pending:
                    parents = set(control_parents.get(node_id, ())) & selected_ids
                    failed = sorted(
                        parent for parent in parents
                        if statuses.get(parent) in {"failed", "blocked", "abstained", "paused"}
                    )
                    if failed:
                        blocked.append((node_id, failed))
                if not blocked:
                    break
                for node_id, failed in blocked:
                    pending.pop(node_id)
                    abstained_parents = [p for p in failed if statuses.get(p) == "abstained"]
                    paused_parents = [p for p in failed if statuses.get(p) == "paused"]
                    if paused_parents and not abstained_parents and not [
                        p for p in failed if statuses.get(p) in {"failed", "blocked"}
                    ]:
                        # Every blocker is paused (reviewing) — propagate the pause
                        # rather than counting this child as a failure. A paused
                        # ancestor means a human is reviewing upstream work; we
                        # leave that hand-off intact and never roll back the edit.
                        statuses[node_id] = "paused"
                        pause_count += 1
                        print(
                            f"  [skip] node_id={node_id} paused: parent(s) awaiting review: "
                            f"{', '.join(paused_parents)}",
                            file=sys.stderr,
                        )
                        continue
                    if abstained_parents and len(abstained_parents) == len(failed):
                        # Every blocker abstained, so a tool that could not run is
                        # all that stands between this node and its gate: it is
                        # unverified too, never a failure. Counting these as failures
                        # is what rolled back a tree no verifier had checked.
                        statuses[node_id] = "abstained"
                        abstain_count += 1
                        print(
                            f"  [skip] node_id={node_id} unverified: parent(s) abstained: "
                            f"{', '.join(abstained_parents)}",
                            file=sys.stderr,
                        )
                        continue
                    # A real failure anywhere in the blocker set outranks an
                    # abstention (fail-closed): the node is blocked and counted.
                    statuses[node_id] = "blocked"
                    fail_count += 1
                    failed_outcomes[node_id] = "blocked by failed parent(s)"
                    print(
                        f"  [skip] node_id={node_id} blocked by failed parent(s): {', '.join(failed)}",
                        file=sys.stderr,
                    )
                if not pending or pause_count > 0:
                    break
            if not pending:
                break

            # Pause drain must come BEFORE the ``if not ready:`` fallback so a
            # parked node's deep descendants (a 4-node chain like
            # ``impl → check → review → pub``) propagate the pause instead of
            # falling into the defensive "unresolved workflow parents" branch,
            # which would count them as failures. Without this ordering the run
            # ends rc=1 / status=failed and rollback runs.
            if pause_count > 0:
                # A human-review pause ended the run already; do not start new
                # work. In-flight serial/parallel work finishes, then the loop
                # exits with `pause_count` counted and `fail_count` untouched.
                for node_id in sorted(pending, key=order.__getitem__):
                    pending.pop(node_id)
                    statuses[node_id] = "paused"
                    pause_count += 1
                    print(
                        f"  [skip] node_id={node_id} not dispatched: run paused for human review",
                        file=sys.stderr,
                    )
                break

            ready = []
            for node_id, field in pending.items():
                parents = set(control_parents.get(node_id, ())) & selected_ids
                if all(statuses.get(parent) == "success" for parent in parents):
                    ready.append(field)
            ready.sort(key=lambda field: order[field[0]])
            if not ready:
                # Defensive fail-closed fallback. Compiler cycle validation makes
                # this unreachable unless a filtered/externally mutated graph is
                # inconsistent with the field list.
                for node_id in sorted(pending, key=order.__getitem__):
                    pending.pop(node_id)
                    statuses[node_id] = "blocked"
                    fail_count += 1
                    failed_outcomes[node_id] = "unresolved workflow parents"
                    print(
                        f"  [skip] node_id={node_id} has unresolved workflow parents",
                        file=sys.stderr,
                    )
                break

            if dispatch_mode == "parallel":
                batch = ready
            elif dispatch_mode == "partitioned":
                batch = []
                for node_type in _NODE_TYPE_ORDER:
                    batch = [field for field in ready if field[1] == node_type]
                    if batch:
                        break
                if not batch:
                    batch = [ready[0]]
            elif ready[0][4] == "parallel" and dispatch_fn is None:
                batch = [field for field in ready if field[4] == "parallel"]
            else:
                batch = [ready[0]]

            for field in batch:
                pending.pop(field[0])
            outcomes = _parallel(batch)
            for field, rc, _finish_reason in outcomes:
                if rc == 0:
                    statuses[field[0]] = "success"
                elif rc == _levels.ABSTAIN_RC:
                    statuses[field[0]] = "abstained"
                    abstain_count += 1
                elif rc == REVIEW_PAUSE_RC:
                    statuses[field[0]] = "paused"
                    pause_count += 1
                else:
                    statuses[field[0]] = "failed"
                    fail_count += 1
                    failed_outcomes[field[0]] = _finish_reason or "failed"

            # ── per-run orchestrator (default on; MO_RUN_ORCHESTRATOR=0 opts out) ──
            # Observe each node outcome at the wave boundary and pick one of
            # advance/help/repair/mutate/promote (see
            # mini_ork/orchestration/runner_orchestrator.py). ``orch_on`` was
            # settled once above, alongside the ``orchestrator.armed`` receipt;
            # with the flag disabled that flag is False and this block is inert.
            # Green nodes are skipped outright, so the no-fail path pays one
            # ledger read per wave.
            #
            # Wired only on this dependency-graph path. The other ``_parallel``
            # call sites below (parallel / partitioned / serial dispatch) stay
            # unwired — matching the kickoff's scope, not an oversight.
            if orch_on:
                _orchestrator_act(live_run_dir, db, run_id, outcomes, repair_edges,
                                  revision_state=locals())

            # ── RB-18: an already-fixed base is not a code problem ─────────
            # The test gate can fail with "no candidate-pass/base-fail delta"
            # (candidate rc=0, base rc=0) while the implementer's delta is empty
            # or bytecode-only. No round can improve that, so end the run
            # terminal ``not_needed`` instead of spending the revise budget
            # (run-1792136781-59220, run-1792136293-92791). Checked BEFORE the
            # revise grouping so the failing gate is never enqueued for a round;
            # ``main`` writes the status after this function returns.
            if fail_count > 0 and _already_satisfied_at_base(live_run_dir):
                already_satisfied = True
                print(
                    "[revise] skipped: test verifier reports base rc=0 and "
                    "candidate rc=0 with an empty/bytecode-only implementer diff "
                    "— already satisfied at base",
                    file=sys.stderr,
                )
                return

            # ── revise loop (retries edges) ────────────────────────────────
            # A failed node that carries a `retries` edge sends its findings
            # back to the edge's target (normally the implementer) instead of
            # blocking its descendants. Group the failures by target so several
            # gates failing in one wave produce ONE combined revise round.
            #
            # Two firing sources feed this loop:
            #   1. The rc channel (F11 of p1-1-condition-edges): ``rc != 0`` on
            #      a node with a ``retries`` edge. This is the historical path
            #      and is unchanged by the new feature.
            #   2. The condition channel (F5/F6): ``rc == 0`` AND the node's
            #      retries edge declares a ``condition:`` clause whose predicate
            #      fires on the node's output artifact. The rc channel stays
            #      authoritative; a missing/non-JSON artifact or a bad pointer
            #      suppresses the fire (F2/F3) and the round simply doesn't
            #      happen. Condition-fired rounds share the same
            #      ``MO_REVISE_ROUNDS`` + per-edge ``max_rounds`` caps (F6).
            revise_groups: dict[str, list[tuple[tuple, int, str]]] = {}
            for field, rc, finish_reason in outcomes:
                if (rc == 0
                        or rc == _levels.ABSTAIN_RC
                        or rc == REVIEW_PAUSE_RC
                        or field[0] not in repair_edges):
                    # An abstention sends nothing back: the findings would be
                    # about a tool that never ran, and re-running the implementer
                    # is the "reflect on the code and replan" the audit forbids.
                    # A pause (REVIEW_PAUSE_RC) sends nothing back either: a
                    # human owns the next move, not another implementer round —
                    # kicking off ``revise/round-1/`` would move the artifact
                    # under review out of the run dir.
                    continue
                if finish_reason == REVIEWER_ESCALATED:
                    # The reviewer said no code round can clear this; a revise
                    # would re-run the implementer on correct code
                    # (run-1792059337-779: three escalates, two wasted rounds).
                    print(f"[revise] skipped for {field[0]}: reviewer escalated "
                          "— a person must act, not another implementer round",
                          file=sys.stderr)
                    continue
                if finish_reason == REVIEWER_VERDICT_UNPARSEABLE:
                    # Nothing to send back: the reviewer judged nothing. Re-running
                    # the implementer would spend a full round on a format failure.
                    print(f"[revise] skipped for {field[0]}: reviewer verdict unparseable "
                          "— no findings to send back", file=sys.stderr)
                    continue
                if _revise_skips_non_verdict(field, finish_reason):
                    # RB-18: a dispatch error/timeout/config refusal produced no
                    # verdict about the code. Re-running the implementer would
                    # spend a full round on absent evidence
                    # (run-1791910825-57872); the source's ordinary failure path
                    # (escalates_to, fail_count, rollback) still fires.
                    print(f"[revise] skipped for {field[0]}: "
                          f"finish_reason={finish_reason} — no verdict produced, "
                          "another implementer round is not warranted",
                          file=sys.stderr)
                    continue
                edge = repair_edges[field[0]]
                target = edge.target
                cap = _round_cap(field[0], edge, escalation_edges, revise_rounds_cap)
                if round_used.get(target, 0) >= cap:
                    continue
                if target not in fields_by_id:
                    # The revise target is not part of THIS run's dispatch
                    # closure — e.g. `recover --from-node test` re-verifies a
                    # tree without re-running the implementer. There is nothing
                    # to send the findings back to, so the revise is impossible:
                    # let the failure stand instead of crashing on the missing
                    # field (KeyError at the reset below) (run-1791469896-2926).
                    print(f"[revise] skipped for {field[0]}: revise target '{target}' "
                          "is outside this run's node closure", file=sys.stderr)
                    continue
                revise_groups.setdefault(target, []).append((field, rc, finish_reason))
            # Second pass: condition-fired rounds (rc==0 + condition predicate
            # fired on the node's output artifact). The rc-fired loop above
            # stays unchanged; this is a parallel channel that lands sources
            # in the same ``revise_groups`` map so the round-merge logic is
            # shared (a wave that produces both an rc-failed node and a
            # condition-fired verifier fires ONE combined round).
            for field, rc, finish_reason in outcomes:
                if rc != 0 or field[0] not in repair_edges:
                    continue
                edge = repair_edges[field[0]]
                # No condition declared on this edge — nothing to evaluate.
                # The legacy 2-tuple contract keeps this branch implicit
                # (CompiledRetryEdge.condition is None for the legacy shape).
                if edge.condition is None:
                    continue
                artifact_text = _condition_artifact_text(live_run_dir, field)
                outcome = evaluate_condition(edge.condition, artifact_text)
                if outcome.warning:
                    # F2/F3: surface the diagnostic so the operator can see
                    # why a predicate did or did not fire. The warning is
                    # always printed regardless of ``fired`` — a fired
                    # predicate with a warning is the negated-missing-key
                    # case and is informational, not an error.
                    print(
                        f"[revise] {field[0]} condition: {outcome.warning}",
                        file=sys.stderr,
                    )
                if not outcome.fired:
                    continue
                target = edge.target
                cap = _round_cap(field[0], edge, escalation_edges, revise_rounds_cap)
                if round_used.get(target, 0) >= cap:
                    # Round cap applies symmetrically to condition-fired and
                    # rc-fired rounds (F6). The cap was already checked for
                    # any rc-fired sources in the same wave — same target,
                    # same cap.
                    print(
                        f"[revise] {field[0]} condition fired but cap "
                        f"{cap} reached; not re-running {target}",
                        file=sys.stderr,
                    )
                    continue
                if target not in fields_by_id:
                    # Same "target outside closure" guard as the rc path. A
                    # condition-fired round that has nowhere to land cannot
                    # be sent back; surface the diagnostic and let the node
                    # stand as a pass.
                    print(f"[revise] skipped for {field[0]}: revise target "
                          f"'{target}' is outside this run's node closure",
                          file=sys.stderr)
                    continue
                # Mark the source with a sentinel finish_reason so the
                # feedback section can pick the compact-JSON-dump fallback
                # (C4 of p1-1-condition-edges) when none of the standard
                # reason keys are populated. The rc stays 0 — only the
                # marker changes.
                revise_groups.setdefault(target, []).append(
                    (field, rc, CONDITION_FIRED_FINISH_REASON))
            # ── RB-18: a filed spec defect ends the round budget ──────────
            # An implementer that wrote spec-test-defect.md / questions.md has
            # said the acceptance test cannot be satisfied by any
            # implementation. Another round cannot change that, so drop the
            # rounds this wave would have fired and let the ordinary failure
            # path escalate (run-1792185781-68028). Checked after both firing
            # channels so a condition-fired round is suppressed too.
            _defect = _spec_defect_report(live_run_dir)
            if _defect is not None and revise_groups:
                revise_groups.clear()
                if not spec_defect_noted:
                    spec_defect_noted = True
                    _defect_name, _defect_text = _defect
                    from mini_ork.cli.execute_handlers import _append_run_note  # noqa: PLC0415

                    print(
                        f"[revise] skipped: implementer filed {_defect_name} — "
                        f"implementer-initiated unsatisfiable-spec: {_defect_text}",
                        file=sys.stderr,
                    )
                    _append_run_note(
                        db, run_id,
                        f"spec-test-defect ({_defect_name}): {_defect_text}",
                    )
            # I8a: identify this wave's regressions against the set of nodes
            # that passed in EARLIER waves, then fold this wave's passes in.
            # Order is load-bearing — computing after the update would classify
            # a source that passed in an earlier wave and fails now as a miss.
            _regressed_now = set(regressed_sources(
                ever_passed, [f[0] for f, rc, _fr in outcomes if rc != 0]))
            ever_passed |= {f[0] for f, rc, _fr in outcomes if rc == 0}
            # Persist the memory so a resumed run starts from this wave, not
            # from nothing. Saving is enrichment: a write failure warns and
            # must not fail a run that otherwise succeeded.
            if recursion is not None:
                try:
                    save_ever_passed(live_run_dir, ever_passed)
                except OSError as exc:
                    sys.stderr.write(
                        f"  [warn] ever-passed record not saved: {exc}\n")
            if revise_groups:
                for target, failed_sources in revise_groups.items():
                    _target_edge = repair_edges[failed_sources[0][0][0]]
                    _target_max = _target_edge.max_rounds
                    # A recursion edge spends the recipe's declared total budget,
                    # not an implicit one. Check once per target per wave, before
                    # the round is charged; a None spend (unreadable ledger) fails
                    # open, matching the orchestrator's budget gate.
                    _escalation_fired = any(
                        _src_field[0] in escalation_edges
                        for _src_field, _src_rc, _src_fr in failed_sources)
                    # In a recipe that declares `recursion:`, ANY repair round
                    # is guarded — a `retries`-edge repair as well as an
                    # `escalates_to` one. The budget cap below keeps its
                    # escalation-only condition.
                    if recursion is not None:
                        _regressed = sorted(
                            _src_field[0]
                            for _src_field, _src_rc, _src_fr in failed_sources
                            if _src_field[0] in _regressed_now)
                        if _regressed:
                            print(
                                f"[revise] recursion regression for {target}: "
                                f"{', '.join(_regressed)} passed in an earlier "
                                "round and now fail — stopping the loop instead "
                                "of revising a passing slice",
                                file=sys.stderr,
                            )
                            from mini_ork.cli.execute_handlers import (  # noqa: PLC0415
                                _append_run_note,
                            )

                            _append_run_note(
                                db, run_id,
                                f"recursion_regression: {target} "
                                f"({', '.join(_regressed)})",
                            )
                            continue
                    if _escalation_fired and recursion is not None:
                        from mini_ork import cost_ledger as _cost_ledger  # noqa: PLC0415

                        _spent = _cost_ledger.run_cost(db, run_id)
                        if (_spent is not None
                                and _spent >= recursion.budget_cap_total_usd):
                            print(
                                f"[revise] recursion budget cap reached for "
                                f"{target}: spent ${_spent:.2f} of "
                                f"${recursion.budget_cap_total_usd:.2f}",
                                file=sys.stderr,
                            )
                            continue
                    round_no = round_used.get(target, 0) + 1
                    round_used[target] = round_no
                    if target in rr_base:
                        # Attempt rr_base+round_no-1 failed; the new one starts.
                        revise_rounds.record_grant(
                            db, run_id, task_class, target,
                            rr_base[target] + round_no,
                            cost_usd=_revise_run_cost())
                    reset_ids = _control_descendants(target)
                    # A target upstream of an implementer (the spec-test author)
                    # keeps its round to itself: the same files under a shared
                    # path would make the implementer's FIRST prompt a revision
                    # round with someone else's findings and no plan.
                    _private = (
                        fields_by_id[target][1] != "implementer"
                        and any(fields_by_id[n][1] == "implementer"
                                for n in reset_ids if n in fields_by_id))
                    _scope = target if _private else ""
                    _fresh_tree = False
                    if fields_by_id[target][1] == "implementer":
                        try:
                            _fresh_tree = fresh_retry.start_round(
                                live_run_dir, run_id, round_no, node=target,
                                alone=all(
                                    n == target or f[1] == "rollback"
                                    or f[1] != "implementer" and (
                                        n in reset_ids
                                        or target in _control_descendants(n))
                                    for n, f in fields_by_id.items()))
                        except fresh_retry.TreeDamaged as exc:
                            # No round on a tree nobody can describe: the
                            # findings stand and the run ends failed.
                            print(f"[revise] {target} not re-run: {exc}",
                                  file=sys.stderr)
                            continue
                    elif _private:
                        # This round changes what the implementer starts from.
                        fresh_retry.forget(live_run_dir)
                    feedback_path = _write_revise_feedback(
                        live_run_dir, round_no, _target_max, failed_sources,
                        scope=_scope, fresh_tree=_fresh_tree)
                    # C4 of p1-1-condition-edges: a condition-fired round
                    # with empty feedback is forbidden (issue-#13 bug class).
                    # An implementer re-running with no findings will guess
                    # and waste the round; fail closed before the next wave.
                    for _src_field, _src_rc, _src_fr in failed_sources:
                        if _src_fr != CONDITION_FIRED_FINISH_REASON:
                            continue
                        _check_condition_feedback_nonempty(
                            live_run_dir, _src_field, feedback_path)
                    _archive_revise_round(
                        live_run_dir, round_no,
                        [fields_by_id[node_id] for node_id in reset_ids
                         if node_id in fields_by_id], scope=_scope)
                    _write_revise_current(
                        live_run_dir, round_no, _target_max, feedback_path,
                        target=target, private=_private,
                        fresh_tree=_fresh_tree)
                    for node_id in reset_ids:
                        if node_id not in fields_by_id:
                            continue
                        prior = statuses.pop(node_id, None)
                        if prior in {"failed", "blocked"}:
                            fail_count -= 1
                            failed_outcomes.pop(node_id, None)
                        pending[node_id] = fields_by_id[node_id]
                    source_names = ", ".join(field[0] for field, _rc, _fr in failed_sources)
                    print(
                        f"[revise] round {round_no}/{_target_max}: {source_names} found "
                        f"problems → re-running {target} with feedback ({feedback_path})",
                        file=sys.stderr,
                    )

        # Rounds-to-pass ledger: settle every revise target's final attempt now,
        # before rollback decides the run's fate. `passed` is the run's own
        # failure count (already final here), so it means "the run was green".
        if rr_base:
            _rr_cost = _revise_run_cost()
            for _rr_target in rr_base:
                revise_rounds.record_outcome(
                    db, run_id, task_class, _rr_target,
                    rr_base[_rr_target] + round_used.get(_rr_target, 0),
                    passed=(fail_count == 0),
                    cost_usd=_rr_cost)

    dependency_aware = any(
        control_parents.get(field[0]) for field in work_fields
    )
    speculative_requested = dispatch_mode == "speculative" or any(
        field[4] == "speculative" for field in work_fields
    )

    # Remote-nodes-02 (D2): wrap the per-node dispatch in a finally that closes
    # the run-scoped workspace session exactly once. SIGTERM triggers the
    # handler above (which closes too) AND a default second-SIGTERM exit; a
    # KeyboardInterrupt from a worker thread falls through here.
    try:
        if not dry_run and run_id and context_env("MO_PLACEMENT", "").strip().lower() == "remote" \
                and not _provision_remote_session(run_id, live_run_dir, db):
            set_status(db, run_id, "failed")
            _maybe_triage_failed_run(db, run_id, home, root)
            return 1
        if speculative_requested:
            # The schema's historical wording promised first-winner replicas, but
            # this executor has no replica identity or loser cancellation. Running
            # an arbitrary graph in this mode could report success after every node
            # failed, so reject it until replica semantics are explicit.
            print("  [config] speculative dispatch requires explicit replica semantics", file=sys.stderr)
            fail_count += 1
        elif dependency_aware:
            _dispatch_dependency_graph()
            if already_satisfied:
                # RB-18: the run is over, but not failed — the base already
                # satisfies the test gate and the implementer changed nothing
                # (or bytecode only). Mirror the operator's ``not_needed``
                # gesture with status + note only: no ``not-needed.json`` (that
                # marker means a human closed the run), and no verdict, rollback
                # or learning writeback on the way out.
                from mini_ork.cli.execute_handlers import _append_run_note  # noqa: PLC0415

                _append_run_note(db, run_id, "already satisfied at base")
                set_status(db, run_id, "not_needed")
                print("not_needed: already satisfied at base")
                return 0
        elif dispatch_mode == "parallel":
            _oc = _parallel(work_fields)
            fail_count += _count_failures(_oc)
            _record_failures(_oc)
            abstain_count += _count_abstains(_oc)
            pause_count += _count_pauses(_oc)
        elif dispatch_mode == "partitioned":
            for node_type in _NODE_TYPE_ORDER:
                if node_type == "rollback":
                    continue
                group = [field for field in work_fields if field[1] == node_type]
                _oc = _parallel(group)
                fail_count += _count_failures(_oc)
                _record_failures(_oc)
                abstain_count += _count_abstains(_oc)
                pause_count += _count_pauses(_oc)
        else:
            pending = []

            def _flush_pending():
                nonlocal fail_count, abstain_count, pause_count, pending
                if pending:
                    _oc = _parallel(pending)
                    fail_count += _count_failures(_oc)
                    _record_failures(_oc)
                    abstain_count += _count_abstains(_oc)
                    pause_count += _count_pauses(_oc)
                    pending = []

            for field in work_fields:
                if field[4] == "parallel" and dispatch_fn is None:
                    pending.append(field)
                    if len(pending) >= _max_parallel():
                        _flush_pending()
                    continue
                _flush_pending()
                rc, _fr = _dispatch_serial(field)
                if rc == _levels.ABSTAIN_RC:
                    abstain_count += 1
                elif rc == REVIEW_PAUSE_RC:
                    pause_count += 1
                elif rc != 0:
                    fail_count += 1
                    failed_outcomes[field[0]] = _fr or "failed"
            _flush_pending()

        if rollback_fields and fail_count > 0:
            for field in rollback_fields:
                _dispatch_serial(field)
        elif rollback_fields:
            print("  [skip] rollback — no failures (escalates_to edge not triggered)")
        # A parked run must NOT emit a verdict, NOT stamp learning, NOT hand
        # off to auto-repair — the edit under review must survive unchanged,
        # and the operator must see one clear signal: status=reviewing, rc=9.
        if fail_count == 0 and pause_count > 0:
            set_status(db, run_id, "reviewing")
            print(
                f"[review] run {run_id} parked for human review — "
                "mini-ork approvals list"
            )
            return REVIEW_PAUSE_RC
        _emit_run_verdict(live_run_dir, fail_count, len(fields_list), task_class=task_class,
                          recovery=args.recovery_active, execution=uuid.uuid4().hex)
        _record_plan_artifact(db, run_id, live_run_dir)
        _post_run_learning(db, live_run_dir, run_id, task_class, fail_count=fail_count)
        if fail_count > 0:
            # RB-30: a failed run must record why. Node ids and their finish
            # reasons, one bounded line (the notes column is read by humans and
            # the IDE); the 300-char cap keeps the head — the count and the
            # first ids/reasons — intact.
            from mini_ork.cli.execute_handlers import _append_run_note  # noqa: PLC0415

            ids = ", ".join(failed_outcomes) if failed_outcomes else "unknown"
            reasons = ", ".join(dict.fromkeys(failed_outcomes.values())) \
                if failed_outcomes else "unknown"
            note = f"failed: {fail_count} node(s): {ids} ({reasons})"
            if len(note) > 300:
                note = note[:299] + "…"
            set_status(db, run_id, "failed")
            _append_run_note(db, run_id, note)
            _maybe_triage_failed_run(db, run_id, home, root)
            sys.stderr.write(f"execute: {fail_count} node(s) failed\n")
            return 1
        if abstain_count > 0:
            # §failure_kind: a verifier could not run its tool, so its node — and
            # every node it gated — is unverified rather than wrong. Withhold the
            # publish and keep the edit for a re-run once the runner is fixed.
            # Deliberately NOT routed to auto-repair, which would replan work no
            # tool had checked. rc 0 mirrors the publisher's own abstain contract
            # (revert_branch must not destroy an abstained edit).
            from mini_ork.cli.execute_handlers import _append_run_note  # noqa: PLC0415

            set_status(db, run_id, "failed")
            _append_run_note(
                db, run_id,
                f"abstained: {abstain_count} node(s) unverified (a verifier could "
                "not run its tool) — publish withheld")
            sys.stderr.write(
                f"[ABSTAIN] execute: {abstain_count} node(s) unverified "
                "(toolchain) — publish withheld, edit kept\n")
            return 0
        # F4: a recipe with NO publisher node never writes a terminal status, so
        # an all-green run left the row at "executing" — the board read it as
        # phantom "working" forever and the reaper's liveness probe had to guess.
        # Finalize here, reusing ``run_reaper.finalize_passed`` (the same function
        # the lifecycle teardown calls): a run that cleared every gate but
        # delivers nothing beyond its run dir is ``published`` with a note saying
        # so. Recipes WITH a publisher already wrote their status, so this
        # no-ops on any terminal row.
        if not any(f[1] == "publisher" for f in fields_list):
            try:
                from mini_ork.orchestration.run_reaper import finalize_passed

                if finalize_passed(
                    db,
                    run_id,
                    "execute: all nodes passed; no publisher node — artifact kept in the run dir",
                ):
                    print("  [status] no publisher node — finalized as published")
            except Exception as exc:  # noqa: BLE001 — teardown is best-effort
                sys.stderr.write(f"[warn] finalize_passed failed: {exc}\n")
        print("\nexecute: all nodes complete")
        return 0
    finally:
        # Remote-nodes-02: tear down the run-scoped workspace session here so
        # a SIGTERM, a worker-thread KeyboardInterrupt, or a normal exit all
        # converge on the same single ``down()`` per run. ``close_run_session``
        # is idempotent and never raises — see workspace_session.py.
        if not dry_run and run_id:
            try:
                os.unlink(os.path.join(live_run_dir, ".pid"))
            except OSError:
                pass
            try:
                from mini_ork.runtime.workspace_session import close_run_session

                # Under `mini-ork run` the lifecycle owns a remote session (its
                # later steps check on the node) and releases it at the end.
                close_run_session(run_id, keep_remote=context_env("MO_REMOTE_SESSION_SCOPE") == "lifecycle")
            except Exception as exc:  # noqa: BLE001
                print(
                    f"[warn] run-level close_run_session failed: {exc}",
                    file=sys.stderr,
                )


def _provision_remote_session(run_id: str, run_dir: str, db) -> bool:
    """remote-nodes-14 §3: bring a ``--placement remote`` run's session up
    BEFORE the first node, so a full node, a failed setup or a failed sync
    surfaces before any LLM spend and the ``remote.setup.step`` checklist
    precedes every ``node_start``. The dispatch path later reuses the same
    registered session. False (after reporting why) fails the run
    ``remote_unavailable``."""
    from mini_ork.runtime.workspace_session import get_run_session

    env = {**context_env_snapshot(), "MINI_ORK_RUN_ID": run_id, "MINI_ORK_RUN_DIR": run_dir}
    try:
        get_run_session(run_id, "remote", env=env)
    except Exception as exc:  # noqa: BLE001 — any provisioning failure ends the run here
        print(f"execute: remote_unavailable: {exc}", file=sys.stderr)
        try:
            from mini_ork.observability.node_events import mo_node_emit
            mo_node_emit(run_id, "remote-workspace", "workspace", "remote.run.failed",
                         json.dumps({"failure_class": "remote_unavailable",
                                     "error": str(exc)[:500]}), db=db)
        except Exception:  # noqa: BLE001 — the event is advisory
            pass
        return False
    return True


# ── post-run learning side-channels ──

#: RB-41: post-run work is not a workflow node. Publishing its own identity
#: keeps the last dispatched node's id (e.g. "rollback") from leaking into
#: post-run diagnoser / gradient-extract sessions: `.last-llm-node`,
#: `agent-<node>.live.jsonl`, and per-node isolation all key off MO_NODE_ID.
#: The runtime layer carries a matching literal in
#: ``mini_ork/runtime/backends/remote.py`` (it must not import the CLI).
POST_RUN_NODE_ID = "post-run"


def _post_run_learning(db, run_dir, run_id, task_class="", fail_count=None,
                       *, force=False):
    """Post-run learning side-channels (each best-effort; never fail the run):

    0. implementer run-verified stamp (opt-in via MO_IMPL_REWARD=run_verified).
       Overwrites the per-row reward on the run's implementer rows with
       ``run_verified@v1`` = (1.0 if fail_count==0 else 0.0) - lam*cost/ref.
       Runs BEFORE step 1 so the rubric fill-ONLY gate doesn't clobber it
       and step 3's advantage recompute sees the stamped values in the same
       run. If ``fail_count`` is None the stamp is skipped (the call site
       was made before the dispatch loop finished counting).
    0b. artifact pass-rate stamp (default ON, opt out with
       MO_ARTIFACT_REWARD=0). Re-stamps each successful implementer trace
       that still carries the exit-code stamp with the pass rate of the
       run's ``verifier_results`` rows recorded during that attempt
       (``reward_source='artifact@v1'``). Runs after 0 so the
       ``run_verified`` opt-in wins, and before the rubric fill + advantage
       recompute so they read the grounded value. Rows with no evidence are
       left untouched; failures are never re-stamped.
    1. rubric grading — fill-ONLY: a per-node reward already on the row
       (status-anchored stamp or eval@v1) encodes within-run lane
       differentiation a uniform rubric value would erase.
    2. conductor outcome reconciliation + GRPO writeback (the global APM face).
    3. region/domain advantage recompute. preferred_lane() reads
       region → domain → global, but the region/domain tables were refreshed
       exclusively inside `mini-ork reflect`, so between reflects the router
       rode stale slice advantages (live DB: region frozen 2026-07-19 while
       APM updated per-run). Full-history window is one cheap EMA step over
       the reward-bearing rows — the same shape reflect runs at since=0.
    4. auto-apply sweep (task #19, AutoSaddler 2608.23041) — bounded top-1
       gradient per agent-prompt target, gated through the same apply_run.
       Opt-in twice (MO_AUTO_APPLY=1 AND MO_APPLY_ENABLED=1): a sweep without
       the master gate would audit but never write, which is pure noise.
    5. OTel / Langfuse export of this run (off unless both Langfuse keys
       resolve through the vault chain; MO_OTEL_EXPORT=0 opts out).
    """
    # Latency gate: the learning side-channels cost 3-5 minutes per run
    # (rubric grading, gradient extraction, pattern induction). A caller that
    # places run completion on the critical path — a scheduler dispatching the
    # next deliverable, a CI loop — can defer them with
    # MO_POST_RUN_LEARNING=0 and settle later with `mini-ork settle <run_id>`,
    # which runs this same function. Default unchanged.
    #
    # ``force`` is for that second caller. ``mini-ork settle`` exists precisely
    # because the variable is set, so re-reading it there would defer again and
    # the command would print "[deferred]" and exit 0 having graded nothing.
    if not force and os.environ.get("MO_POST_RUN_LEARNING", "1").strip().lower() in {
            "0", "off", "false", "no", "skip"}:
        print("  [skip] post-run learning deferred (MO_POST_RUN_LEARNING=0); "
              f"settle with: mini-ork settle {run_id}")
        return
    # RB-41: give post-run work its own identity before any side channel runs.
    # ``publish_env`` dual-writes the contextvar (read by
    # ``run_nodes.node_id_for``) and ``os.environ`` (read by llm_dispatch's
    # ``.last-llm-node``, trace_store, and the live-sidecar naming). It is
    # deliberately NOT scoped/restored: post-run child processes must inherit
    # "post-run", not the last dispatched node's id.
    publish_env({ENV_NODE_ID: POST_RUN_NODE_ID})
    if (os.environ.get("MO_IMPL_REWARD", "") == "run_verified"
            and fail_count is not None):
        try:
            from mini_ork.learning import writeback as _wb_impl_reward  # noqa: PLC0415
            _wb_impl_reward.stamp_impl_run_verified(
                db, run_id, verified=(fail_count == 0))
        except Exception:
            pass
    if os.environ.get("MO_ARTIFACT_REWARD", "1") != "0":
        try:
            from mini_ork.learning import writeback as _wb_artifact  # noqa: PLC0415
            _wb_artifact.stamp_artifact_rewards(db, run_id)
        except Exception:
            pass
    if os.environ.get("MO_GRADE_RUN_REWARD", "1") == "1":
        try:
            from mini_ork import trace_store  # noqa: PLC0415
            trace_store.grade_run_reward(run_dir, run_id, db=db)
        except Exception:
            pass
    if os.environ.get("MO_LEARNING_WRITEBACK", "1") == "1":
        try:
            learning_update_conductor_outcomes(db)
            write_grpo_advantages(db)
        except Exception:
            pass
    if os.environ.get("MO_LANE_ROUTER", "1") != "0":
        try:
            from mini_ork import lane_router  # noqa: PLC0415
            lane_router.recompute_advantages(since=0, db=db)
        except Exception:
            pass
    if (os.environ.get("MO_AUTO_APPLY", "0") == "1"
            and os.environ.get("MO_APPLY_ENABLED", "0") == "1"
            and task_class):
        try:
            from mini_ork.cli import apply as _apply  # noqa: PLC0415
            _apply.auto_sweep(task_class, db=db)
        except Exception:
            pass

    # 5. OTel / Langfuse export of this run (off unless both Langfuse keys
    #    resolve through the vault chain; MO_OTEL_EXPORT=0 opts out).
    try:
        from mini_ork import otel_export  # noqa: PLC0415
        otel_export.export_after_run(run_id, db)
    except Exception:  # noqa: BLE001 — telemetry must never fail a run
        pass


# These are the deterministic operations _dispatch_node's live (non-dry-run)
# branches wire around the LLM call: DB status/cost writes and the "capture
# coin-flip" output applier. Ported + parity-gated ahead of the live routing
# (whose LLM dispatch is integration territory).
#
# ── per-node live-path support helpers (deterministic; increment 4) ──

def _is_attempt_marker(segment: str) -> bool:
    """``attempt <n> started <UTC iso>`` — the per-attempt boundary note."""
    parts = str(segment or "").split(" ", 3)
    return (len(parts) >= 3 and parts[0] == "attempt"
            and parts[1].isdigit() and parts[2] == "started")


def _attempt_marker_number(notes) -> int:
    """The highest ``attempt <n> started`` number recorded in ``notes``, or 0."""
    numbers = [int(seg.strip().split(" ")[1])
               for seg in str(notes or "").split("; ")
               if _is_attempt_marker(seg.strip())]
    return max(numbers, default=0)


def _attempt_boundary_note(notes, *, prior_attempt: bool) -> str:
    """The ``attempt <n> started <UTC iso>`` segment a live-status write appends.

    ``n`` continues the marker already in ``notes``. A row whose attempt 1
    predates the marker — it carries a verdict or an end stamp — revives as
    attempt 2; a fresh row starts at 1.
    """
    last = _attempt_marker_number(notes)
    n = last + 1 if last else (2 if prior_attempt else 1)
    return f"attempt {n} started {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}"


def set_status(db, run_id, new_status, *, dry_run=False):
    """Retrying task_runs status write; terminal states stamp ended_at + duration_ms.

    A live status clears the end stamp and verdict instead: the row has not
    ended, and this call is the per-attempt boundary. It KEEPS the accumulated
    ``duration_ms`` so a revive does not lose the earlier attempts' active
    time (see the branch below).

    Raises ``RuntimeError`` when the write cannot be made: after the retries for
    a locked/busy DB, at once for anything else (a missing table does not heal
    by waiting). It used to print ``[warn]`` and return, and a terminal status
    that never landed left the run reading as in flight forever (K0 root cause
    #1, zero-fallback)."""
    if dry_run or not db or not run_id or not os.path.isfile(db):
        return
    terminal = _run_status.TERMINAL
    last_err = None
    for attempt in range(3):
        try:
            con = sqlite3.connect(db, timeout=15.0)
            con.execute("PRAGMA busy_timeout = 15000")
            con.execute("PRAGMA journal_mode=WAL")
            try:
                if new_status in terminal:
                    now = int(time.time())
                    # ``duration_ms`` is the run's ACTIVE time. A revived row
                    # arrives with its earlier attempts' time already
                    # accumulated and no end stamp (the live branch below
                    # preserves both), so the close must add only this
                    # attempt — see run_status.close_duration_ms. The old
                    # ``ended_at - created_at`` recompute folded in every idle
                    # day between attempts (run-1792151796-92942: 66.7 h
                    # reported for ~4.9 h of activity).
                    columns = {info[1] for info in con.execute(
                        "PRAGMA table_info(task_runs)").fetchall()}
                    present = [c for c in ("notes", "duration_ms", "ended_at",
                                           "updated_at", "created_at")
                               if c in columns]
                    row = con.execute(
                        f"SELECT {', '.join(present)} FROM task_runs WHERE id = ?",
                        (run_id,)).fetchone() if present else None
                    data = dict(zip(present, row)) if row else {}
                    prior_end = data.get("ended_at")
                    ended_at = now if prior_end is None else int(prior_end)
                    duration = _run_status.close_duration_ms(
                        data.get("duration_ms") or 0, data.get("notes"),
                        ended_at=ended_at,
                        updated_at=data.get("updated_at"),
                        created_at=data.get("created_at"),
                        already_closed=prior_end is not None)
                    assignments = ["status = ?", "updated_at = ?"]
                    values = [new_status, now]
                    if "ended_at" in columns:
                        assignments.append("ended_at = COALESCE(ended_at, ?)")
                        values.append(now)
                    if "duration_ms" in columns:
                        assignments.append("duration_ms = ?")
                        values.append(duration)
                    values.append(run_id)
                    con.execute(
                        f"UPDATE task_runs SET {', '.join(assignments)} WHERE id = ?",
                        values)
                else:
                    # A live status means the run has not ended, so the row must
                    # carry no end stamp. This write is also the ATTEMPT boundary
                    # — the executor marks ``executing`` once per ``run`` /
                    # ``resume`` / ``recover`` (execute.py:1228) — and the
                    # terminal branch above keeps the FIRST attempt's stamp via
                    # ``COALESCE(ended_at, ?)``, deliberately, because several
                    # writers can close one attempt (publisher, executor,
                    # ``finalize_passed``) and must not fight over it. Nothing
                    # distinguished a *second* attempt, so a revived row kept the
                    # dead attempt's end for good: measured 2026-10-16,
                    # run-1792059337-779 still read ``ended_at`` 2026-10-15
                    # 13:04:07 with the first attempt's 48m ``duration_ms`` after
                    # two revives, so an ``ended_at``-keyed monitor never saw the
                    # recovery at all.
                    #
                    # ``duration_ms`` is KEPT: it is accumulated active time,
                    # and the terminal branch above adds only the segment since
                    # this attempt's marker. Zeroing it here would lose the
                    # earlier attempts (reviewer finding on
                    # rbf-duration-20261020-224235: a revived run published at
                    # 100000 instead of ~150000). Same rule as
                    # ``web.control._restore_status``.
                    # Some callers run against a task_runs stub older than the
                    # notes/verdict columns. Clear and stamp only what exists.
                    columns = {info[1] for info in con.execute(
                        "PRAGMA table_info(task_runs)").fetchall()}
                    present = [c for c in ("notes", "verdict", "ended_at",
                                           "duration_ms", "updated_at")
                               if c in columns]
                    row = con.execute(
                        f"SELECT {', '.join(present)} FROM task_runs WHERE id = ?",
                        (run_id,)).fetchone() if present else None
                    data = dict(zip(present, row)) if row else {}
                    prior_attempt = (data.get("verdict") is not None
                                     or data.get("ended_at") is not None)
                    # A REVIEW PARK is a live write that does not close the
                    # attempt: ``reviewing`` updates ``updated_at`` and keeps
                    # the row live, and the approve path re-enters here with
                    # ``executing``. That row still carries the previous
                    # attempt marker and the accumulated time stops at the
                    # marker, so the park's active segment — marker start to
                    # the park write — would otherwise be lost (a close right
                    # after the resume measured 0 ms). Fold it in before the
                    # new marker starts the next attempt.
                    carry_ms = 0
                    if (new_status == "executing"
                            and data.get("ended_at") is None):
                        start = _run_status.attempt_start_epoch(data.get("notes"))
                        last_write = data.get("updated_at")
                        if start is not None and last_write is not None:
                            carry_ms = max(int(last_write) - int(start), 0) * 1000
                    assignments = ["status = ?", "updated_at = ?"]
                    values = [new_status, int(time.time())]
                    if "verdict" in columns:
                        assignments.append("verdict = NULL")
                    if "ended_at" in columns:
                        assignments.append("ended_at = NULL")
                    if "duration_ms" in columns:
                        assignments.append("duration_ms = COALESCE(duration_ms, 0) + ?")
                        values.append(carry_ms)
                    # One marker per execute pass: only the transition into
                    # ``executing`` starts an attempt. A review park
                    # (``reviewing``) is the same attempt and must not count.
                    if "notes" in columns and new_status == "executing":
                        assignments.append(
                            "notes = COALESCE(notes || '; ', '') || ?")
                        values.append(_attempt_boundary_note(
                            data.get("notes"), prior_attempt=prior_attempt))
                    values.append(run_id)
                    con.execute(
                        f"UPDATE task_runs SET {', '.join(assignments)} WHERE id = ?",
                        values)
                con.commit()
                last_err = None
                break
            finally:
                con.close()
        except sqlite3.OperationalError as e:
            last_err = e
            msg = str(e).lower()
            if "locked" not in msg and "busy" not in msg:
                break  # not transient — retrying cannot help
            time.sleep(0.5 * (attempt + 1))
    if last_err is not None:
        raise RuntimeError(f"set_status({new_status!r}) for {run_id} could not be written: {last_err}") from last_err
    if new_status == "published":
        # RB-17: the run's own pending gates must stop blocking dispatch the
        # moment it publishes. This is the single status funnel the publisher
        # (and the no-publisher finalize path) writes through; gate settle is
        # fail-soft on purpose — a gating hiccup must never fail a publish.
        try:
            from mini_ork.recovery import retry_notify  # noqa: PLC0415

            retry_notify.settle_gates_for_run(
                os.path.dirname(os.path.abspath(db)), run_id,
                "run published — pending gates settled")
        except Exception:  # noqa: BLE001
            pass


def charge_node_cost(db, run_id, cost_file="", *, dry_run=False, root=None):
    """Verbatim port of _d022_charge_node_cost: charge the node's real LLM cost
    (from the .last-llm-cost sidecar; $0.01 placeholder otherwise), then the
    reactive cost-pause check (bash lib seam — sets MO_NODE_FINISH_REASON)."""
    if dry_run or not db or not run_id or not os.path.isfile(db):
        return
    cost = "0.01"
    if cost_file and os.path.isfile(cost_file):
        raw = open(cost_file).read().strip()
        try:
            v = float(raw)
            # Upper bound is a garbage-value guard, not a plausibility clamp:
            # the old `v < 10` silently re-billed every node whose real bill
            # hit $10+ at $0.01 — on the live DB that zeroed ~$425 of June
            # 2026 giant-context runs from task_runs (run-1781280905: $40.79
            # real, $0.62 recorded). $1000 keeps the guard against corrupt
            # sidecars while admitting any legitimate per-node bill.
            if 0 < v < 1000:
                cost = raw
        except ValueError:
            pass
    try:
        con = sqlite3.connect(db)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA busy_timeout=5000")
        con.execute("UPDATE task_runs SET cost_usd = COALESCE(cost_usd,0) + ?, updated_at = ? WHERE id = ?",
                    (float(cost), int(time.time()), run_id))
        con.commit(); con.close()
    except Exception:
        pass
    try:
        from mini_ork.dispatch import cost_pause

        # Charge the sidecar delta first (it is the only number available when
        # llm_calls has no rows yet), then raise the meter to the ledger total.
        # The sidecar holds ONE call's cost — the last one to write it — so a
        # node that dispatches several lanes (a judge/review panel, a fan-out
        # implementer) moves it by the last call while the run spent the sum;
        # ``reconcile`` uses ``max``, so the two cannot spend the same dollar
        # twice and a lagging ledger cannot lose the delta either.
        from mini_ork import cost_ledger
        paused = cost_pause.check(run_id, float(cost))
        ledger_total = cost_ledger.run_cost(db, run_id)
        if ledger_total is not None and cost_pause.reconcile(run_id, ledger_total) != 0:
            paused = 2
        if paused != 0:
            publish_env({"MO_NODE_FINISH_REASON": "paused_for_approval"})
    except Exception:
        pass


def apply_impl_output(impl_log, target):
    """Verbatim port of mo_apply_impl_output (the 'capture coin-flip' fix): when
    the implementer applied NOTHING to the tree, parse its text output for a
    unified diff (git apply) or fenced file blocks with a path marker (write the
    files). Path-safe: rejects absolute / .. / out-of-target paths."""
    if os.environ.get("MO_APPLY_IMPL_OUTPUT", "1") != "1":
        return
    if not (impl_log and os.path.isfile(impl_log) and os.path.getsize(impl_log) > 0
            and os.path.isdir(target)):
        return
    porc = subprocess.run(["git", "-C", target, "status", "--porcelain"],
                          capture_output=True, text=True).stdout
    if porc.splitlines()[:1]:
        return
    text = open(impl_log, encoding="utf-8", errors="replace").read()
    target_real = os.path.realpath(target)

    def safe_path(p):
        p = p.strip().strip('`"\'')
        if not p or os.path.isabs(p) or ".." in p.split("/"):
            return None
        full = os.path.realpath(os.path.join(target_real, p))
        if not full.startswith(target_real + os.sep):
            return None
        return p

    applied = []
    if re.search(r"^--- (a/|/dev/null)", text, re.M) and re.search(r"^\+\+\+ b/", text, re.M):
        m = re.search(r"(^--- .*?)(?=\n```|\Z)", text, re.S | re.M)
        if m:
            try:
                subprocess.run(["git", "-C", target, "apply", "--whitespace=nowarn", "-"],
                               input=m.group(1), text=True, capture_output=True, check=True)
                applied.append("<unified-diff>")
            except subprocess.CalledProcessError as exc:
                # Partial-apply accounting (roadmap Step 1 / A5): a failed
                # `git apply` used to vanish silently — the run continued
                # believing capture succeeded. Behavior is unchanged (fall
                # through to the fenced-block parser) but the failure is now
                # observable, with the rejected hunks counted.
                rejected = (exc.stderr or "").count("error: patch failed")
                print(f"  [warn] apply-impl-output: git apply failed "
                      f"({rejected} hunk(s) rejected) — trying fenced-block fallback",
                      file=sys.stderr)
    if not applied:
        lines = text.splitlines()
        i = 0
        while i < len(lines):
            line = lines[i]
            fm = re.match(r"^```[\w+-]*\s+(?:file=|path=)?([\w./_-]+\.[\w]+)\s*$", line)
            path = safe_path(fm.group(1)) if fm else None
            if not path and line.startswith("```") and line.strip() != "```":
                path = None
            if not path and line.startswith("```"):
                for back in range(1, 4):
                    if i - back < 0:
                        break
                    pm = re.match(
                        r"^\s*(?:#{2,4}\s*)?(?:\*\*)?(?:FILE:|File:|file:)?\s*`?"
                        r"([\w./_-]+\.(?:py|sh|md|yaml|yml|json|toml|txt|cfg|ini))`?:?(?:\*\*)?\s*$",
                        lines[i - back])
                    if pm:
                        path = safe_path(pm.group(1))
                        break
            if line.startswith("```") and path:
                body = []
                i += 1
                while i < len(lines) and not lines[i].startswith("```"):
                    body.append(lines[i])
                    i += 1
                if body:
                    full = os.path.join(target_real, path)
                    os.makedirs(os.path.dirname(full) or ".", exist_ok=True)
                    with open(full, "w", encoding="utf-8") as fh:
                        fh.write("\n".join(body) + "\n")
                    applied.append(path)
            i += 1
    if applied:
        print("  [apply-impl-output] applied from implementer text: " + ", ".join(applied))


# ── live per-node routing (increment 5) ──
#
# The live (non-dry-run) counterpart of _dry_dispatch_node. The LLM call is an
# injectable seam (dispatch_fn(task_class, node_type, prompt) -> (rc, text));
# the deterministic wiring around it — output-file naming, preserve-agent-Write,
# apply_impl_output, the reviewer verdict gate, cost charge, status — is ported.
# Trace writes + heartbeats + context assembly + oracle gates are best-effort
# seams (the run's pass/fail result does not depend on them). Recipe-specific
# dispatchers (per_feature/epic/minimal-scaffold) and the publisher commit
# delegate to their existing scripts. This makes main()'s live path functional
# with the LLM as the one integration seam.

def _extract_verdict(root, review_file) -> str:
    p = os.path.join(root, "lib", "extract_verdict.py")
    if not os.path.isfile(p):
        return "unknown"
    r = subprocess.run(["python3", p, review_file], capture_output=True, text=True)
    return (r.stdout.strip() or "unknown") if r.returncode == 0 else "unknown"


VERIFIER_PRODUCED_ARTIFACTS = frozenset({"verdict.json"})


def _record_plan_artifact(db, run_id: str, run_dir: str) -> None:
    """Stamp ``task_runs.plan_path`` with the plan the run actually produced.

    ``plan_path`` was only ever written by ``mini-ork plan`` — the generic plan
    runtime. A recipe that plans *inside* its DAG leaves it empty: epic-runner's
    planner is an LLM node that writes ``epic-runner-plan.json`` mid-run, so the
    column stayed null and every reader keyed on it (or on a literal
    ``plan.json``) reported "no plan" for a run whose plan was sitting in the run
    directory. Called after the DAG, i.e. after that write can have happened.

    Best-effort by design: the plan is already on disk, and a DB hiccup here
    must never turn a green run red. An existing non-empty ``plan_path`` is
    never overwritten — ``mini-ork plan`` recorded the plan the DAG was built
    from, which outranks anything found by name afterwards.
    """
    if not db or not run_id or not run_dir:
        return
    try:
        # Imported lazily: the resolver lives beside the plan runtime so the
        # writer and the run-page readers share one definition.
        from mini_ork.cli.plan import plan_artifact

        path = plan_artifact(run_dir)
    except Exception as exc:  # noqa: BLE001 — recording is best-effort
        sys.stderr.write(f"[warn] plan artifact resolution failed: {exc}\n")
        return
    if path is None:
        return
    try:
        con = sqlite3.connect(db, timeout=15.0)
        try:
            con.execute("PRAGMA busy_timeout = 15000")
            con.execute(
                "UPDATE task_runs SET plan_path = ?, updated_at = ? "
                "WHERE id = ? AND (plan_path IS NULL OR plan_path = '')",
                (str(path), int(time.time()), run_id),
            )
            con.commit()
        finally:
            con.close()
    except Exception as exc:  # noqa: BLE001 — recording is best-effort
        sys.stderr.write(f"[warn] could not record plan_path for {run_id}: {exc}\n")


def _required_artifacts_ok(plan_path, *, skip_verifier_outputs=False) -> bool:
    """Hollow-run guard for the verifier node (parity: bash _mo_required_artifacts_ok).
    A recipe that declares a concrete, run-local artifact (an ABSOLUTE, env-expanded
    artifact_contract path such as ``${MINI_ORK_RUN_DIR}/framework-edit.diff``) but
    produces nothing — missing OR zero-byte — fails. Relative canonical outputs are
    publish-targets (exempt), so a genuine artifact is never false-failed. Returns
    True when all required artifacts exist + are non-empty (or none apply).

    ``skip_verifier_outputs`` exempts artifacts the verifiers THEMSELVES write
    (``verdict.json``). Checked before the verifier runs, requiring them is
    circular: every framework-edit build failed both verifier nodes on its own
    not-yet-written verdict, skipped the reviewer and rolled back (6/6 builds,
    2026-10-05). The verifier handler re-runs the full check after the scripts,
    so a verifier that never writes its verdict still fails."""
    if not plan_path or not os.path.isfile(plan_path):
        return True
    try:
        ac = json.load(open(plan_path, encoding="utf-8")).get("artifact_contract", {})
    except Exception:
        return True
    if not isinstance(ac, dict):
        return True
    ok = True
    seen: set[str] = set()
    for key in ("required_artifacts", "outputs"):
        for raw in ac.get(key, []) or []:
            p = os.path.expandvars(str(raw))
            if not os.path.isabs(p) or p in seen:
                continue
            if skip_verifier_outputs and os.path.basename(p) in VERIFIER_PRODUCED_ARTIFACTS:
                continue
            seen.add(p)
            if not (os.path.isfile(p) and os.path.getsize(p) > 0):
                sys.stderr.write(f"  [fail] required artifact missing or empty: {p}\n")
                ok = False
    return ok


def _verifier_runs_before_implementer(workflow, node_id) -> bool:
    """Return whether ``node_id`` is a pre-implementation verifier.

    Baseline/parity capture nodes intentionally run before an implementer can
    produce the plan's final artifacts. Applying the hollow-run artifact guard
    to that phase creates a false failed-node count even when the baseline
    verifier itself passes. A workflow with no implementer is entirely
    pre-implementation: its verifier scripts may be deterministic artifact
    producers, so they must run their own contracts. Unknown or malformed
    workflows fail closed by returning ``False``.
    """
    if not workflow or not node_id or not os.path.isfile(workflow):
        return False
    try:
        import yaml  # noqa: PLC0415
        nodes = (yaml.safe_load(open(workflow, encoding="utf-8")) or {}).get("nodes") or []
        current = next(i for i, node in enumerate(nodes) if node.get("name") == node_id)
        first_implementer = next(
            (i for i, node in enumerate(nodes) if node.get("type") == "implementer"),
            None,
        )
    except (OSError, StopIteration, TypeError, AttributeError):
        return False
    if first_implementer is None:
        return True
    return current < first_implementer


def _verifier_argv(script):
    """Extension-native verifier dispatch: ``.py`` runs under the current
    interpreter; ``.sh`` keeps working via bash (user-facing contract) with a
    one-line deprecation warning; anything else keeps legacy bash behavior."""
    if script.endswith(".py"):
        return [sys.executable, script]
    if script.endswith(".sh"):
        print(f"warning: verifier '{script}' is a bash script — .sh verifiers are deprecated, port to .py",
              file=sys.stderr)
    return ["bash", script]


def _run_verifier_ref(script, evidence_path, *, plan_path="", artifact_path="", cwd=None, run_dir=""):
    """Run the verifier script, capture it, and treat {"pass": true} as success.

    Routes the subprocess through ``mini_ork.runtime.contract.run_check``
    so the same call site serves both the local placement (legacy
    ``subprocess.run`` byte-identical) and remote placement (epic
    remote-nodes-11): under remote placement the verifier runs against
    the replica, the cwd + env + argv reach the run's PathMap, the
    evidence lands in the run-dir and arrives through the pull (the
    fallback path writes it directly when the pull missed it).
    """
    if not cwd:
        # Prefer the pinned target from run_profile.json["roots"]; fall back
        # to MO_TARGET_CWD for legacy run dirs created without the record.
        roots = load_run_roots(run_dir) if run_dir else None
        cwd = (roots.target if roots else (context_env("MO_TARGET_CWD") or os.getcwd()))
    verifier_env = {**os.environ,
                    "MINI_ORK_PLAN_PATH": plan_path,
                    "ARTIFACT_PATH": artifact_path}
    verifier_env = {str(k): str(v) for k, v in verifier_env.items()}
    # A direct ``mini-ork execute`` invocation may know the run directory only
    # through ``evidence_path``/``run_dir`` and not export MINI_ORK_RUN_DIR.
    # Recipe verifiers use that variable as their artifact namespace, so make
    # the executor-to-verifier boundary explicit instead of relying on an
    # outer CLI process to have populated it. Override (not ``setdefault``): an
    # ambient value from the shell that launched the run is not this verifier's
    # namespace, and inheriting it pointed the verifier at the wrong run dir.
    verifier_run_dir = run_dir or os.path.dirname(evidence_path)
    if verifier_run_dir:
        verifier_env["MINI_ORK_RUN_DIR"] = verifier_run_dir
    # A ``.py`` verifier runs in the TARGET repo, where ``mini_ork`` resolves to
    # whatever the interpreter finds (a venv editable install, or nothing in a
    # vendored install) — not necessarily the engine running this executor. Live
    # smoke (2026-10-05): the code-fix verifier imported a stale checkout, so the
    # new suite-adequacy audit abstained as `module-unavailable`. Put the
    # executing engine first so verifiers judge with the code that dispatched them.
    engine_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
    inherited = verifier_env.get("PYTHONPATH", "")
    verifier_env["PYTHONPATH"] = (engine_root + os.pathsep + inherited) if inherited else engine_root
    # ``run_check`` handles the local-vs-remote routing; the legacy
    # ``subprocess.run(..., stdout=fh, stderr=STDOUT)`` shape is preserved
    # on the local branch. Under remote placement, the helper writes the
    # merged output to ``evidence_path`` from the run-dir pull's content
    # (falling back to the exec'd ``output`` string when the pull missed).
    argv = _verifier_argv(script)
    started_at = time.time()
    # Bound the child. A verifier that blocks — a held lock, stdin, a network
    # mount, a wedged descendant — otherwise holds the whole run forever: the
    # stale-heartbeat watchdog and ``--deadline`` are checked only *between*
    # stages, so neither can interrupt an in-flight child. The operator's node
    # bound (``MO_NODE_TIMEOUT_S``, default 1500s) is the same budget every
    # other node type already gets.
    from mini_ork.cli.execute_handlers import _pinned_node_timeout  # noqa: PLC0415
    rc, _ = run_check(argv, cwd=cwd, env=verifier_env,
                      evidence_path=evidence_path,
                      timeout=_pinned_node_timeout())
    ended_at = time.time()
    # Best-effort command recording (kickoff ide-node-commands §1). Inlined
    # to keep the module surface flat — no top-level name beyond
    # ``_run_verifier_ref`` itself. Writes <run_dir>/node-cmd/<stem>.json
    # with argv/cmd/cwd/env/rc/timing so the IDE's stream view can render
    # the full command and its output for non-agent nodes. Must never
    # raise (caller's rc and evidence bytes are byte-identical to the
    # legacy path); only the whitelisted env keys are projected.
    try:
        import shlex as _shlex  # noqa: WPS433 — local to keep shlex off the module surface
        _record_env_whitelist = (
            "MINI_ORK_PLAN_PATH",
            "ARTIFACT_PATH",
            "MINI_ORK_RUN_DIR",
            "MINI_ORK_RUN_ID",
            "MO_TARGET_CWD",
            "PYTHONPATH",
        )
        target_run_dir = run_dir or os.path.dirname(evidence_path) or ""
        if target_run_dir:
            ev_stem = os.path.basename(evidence_path or "")
            for sfx in (".log", ".json"):
                if ev_stem.endswith(sfx):
                    ev_stem = ev_stem[: -len(sfx)]
                    break
            if ev_stem.startswith("verifier_"):
                ev_stem = ev_stem[len("verifier_") :]
            if ev_stem:
                record_dir = os.path.join(target_run_dir, "node-cmd")
                record_path = os.path.join(record_dir, f"verifier_{ev_stem}.json")
                safe_env = {k: verifier_env[k] for k in _record_env_whitelist if k in verifier_env}
                _record_payload = {
                    "script": script,
                    "argv": [str(a) for a in argv],
                    "cmd": _shlex.join([str(a) for a in argv]),
                    "cwd": cwd or "",
                    "env": safe_env,
                    "started_at": float(started_at),
                    "ended_at": float(ended_at),
                    "rc": int(rc) if rc is not None else None,
                    "output_path": evidence_path or "",
                }
                try:
                    os.makedirs(record_dir, exist_ok=True)
                except OSError:
                    pass
                else:
                    try:
                        write_json_atomic(record_path, _record_payload)
                    except OSError:
                        # Read-only filesystem, permission denied, etc. —
                        # silently no-op, never raise: this is a sidecar,
                        # not a control flow input.
                        pass
    except Exception:
        pass
    if not os.path.getsize(evidence_path):
        open(evidence_path, "w").write(f"vacuous pass: verifier exited {rc} but wrote no evidence")
        return 1
    try:
        payload = json.load(open(evidence_path))
    except Exception:
        # Evidence is stdout+stderr merged: a warning line (e.g. tarfile's
        # DeprecationWarning on 3.13) in front of the JSON envelope used to
        # make the strict parse fail, and the script's own ``sys.exit(0)``
        # then turned a failed gate into a pass (audit RB-02a). Read the
        # payload tolerantly instead: a sole JSON object, else the last
        # object carrying a boolean ``pass``.
        payload = _levels.read_single_verifier_payload(evidence_path)
        if payload is None:
            for candidate in _levels._iter_json_objects(evidence_path):
                if isinstance(candidate.get("pass"), bool):
                    payload = candidate
                    break
    if not isinstance(payload, dict) or "pass" not in payload:
        return rc  # non-JSON evidence → propagate the script's rc
    declared = str(payload.get("status") or "").strip().lower()
    # ``pass: true`` wins, exactly as in the canonical ``abstain_kind`` (which
    # abstains only when ``pass is not True``). Producers use the pair to say
    # two different things: code-fix's ``emit_unverified`` prints ``pass:
    # false`` + this status for "no verdict", while ``fallback_guard`` prints
    # ``pass: true`` + this status for a NON-GATING "no subject to check"
    # (no change surface, guard module missing). Reading the second as an
    # abstention withholds the publish of every patch that touches no file
    # the guard scans — the whole run, not just that check.
    if declared in ("unverified", "abstain") and payload.get("pass") is not True:
        # The canonical abstain contract: the ENVELOPE decides, not the exit
        # code. A verifier that says ``status: unverified`` never judged the
        # code — code-fix's ``emit_unverified`` prints ``pass: false`` with that
        # status and exits 0, another verifier may exit 1 on purpose. Both mean
        # "no verdict", so both become the executor's abstain rc.
        #
        # Before this, whether an abstention refuted the change or greened the
        # node depended on how the evidence file happened to parse: with a
        # warning line in front, merged evidence fell through the tolerant parse
        # and returned the script's own rc (0); as a sole JSON object it fell to
        # the ``pass`` bit and returned 1 — the same verdict, opposite outcomes,
        # and a node counted as failed for a check nothing ran (audit 2026-11-04
        # ``p1-2-abstention-contracts``). ``skipped`` is deliberately NOT here:
        # a skip declares the verifier has no subject (no toolchain for this
        # language), and its ``pass`` bit is still the answer; the level gate
        # already refuses to mint PROVEN from one.
        return _levels.ABSTAIN_RC
    if _levels.abstain_kind(payload):
        # The verifier declared it could not run its tool (audit 2026-10-11).
        # That is an abstention, not a verdict about the code: a distinct rc so
        # the dispatch loop can leave fail_count alone and withhold the publish.
        return _levels.ABSTAIN_RC
    return 0 if payload.get("pass") is True else 1


def _default_llm_dispatch(root):
    """The real LLM seam: call the native dispatcher, capturing stdout+stderr as
    the node result — mirrors bash's
    RESULT=$(llm_dispatch --task-class X --node-type Y --prompt-text Z 2>&1)."""
    def d(task_class, node_type, prompt):
        from mini_ork.dispatch import llm_dispatch
        model = context_env("MO_DISPATCH_CHAIN") or node_type
        captured = io.StringIO()
        try:
            with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
                rc = llm_dispatch.llm_dispatch(
                    ["--task-class", task_class, "--node-type", node_type,
                     "--model", model, "--prompt-text", prompt],
                    root=root,
                )
            return rc, captured.getvalue()
        except Exception as exc:
            # Every handler keeps only the rc of a failed dispatch, so without this
            # line the cause never reaches execute.log.
            sys.stderr.write(f"  [dispatch] {node_type}: llm_dispatch raised {exc!r}\n")
            if _is_remote_unavailable(exc):
                # RBF-22a: name the outage so the retry loop and the diagnosis
                # can tell a remote read timeout apart from a code failure. The
                # rc stays non-zero — the node still failed, and must retry.
                return 1, (
                    captured.getvalue()
                    + f"{_REMOTE_UNAVAILABLE_SENTINEL}: {exc}"
                )
            return 1, captured.getvalue() + str(exc)
    return d


# Process-start floor for the stale-heartbeat watchdog: heartbeats older than
# this belong to a *previous* process (their node_start was never closed), not
# to a hang in the current attempt. Recorded once at module import. A caller
# may pin it explicitly via `MO_EXEC_STARTED_MS` (unset by default) so a
# spawned worker can judge against its parent's start.
_EXEC_STARTED_MS = int(time.time() * 1000)


def _watchdog_stale_heartbeat(root, db, run_id):
    """Port of bash `_mo_watchdog_check_stale_heartbeats` (embedded python). Returns
    '<node>\\t<ts>' for the first node whose last heartbeat is older than the timeout
    and not covered by a node_end, else '' (also '' on any error — best-effort)."""
    db = os.environ.get("MINI_ORK_DB", db)
    if not run_id or not db or not os.path.isfile(db):
        return ""
    try:
        timeout_ms = int(float(os.environ.get("MO_HEARTBEAT_TIMEOUT_S", "300")) * 1000)
    except ValueError:
        timeout_ms = 300000
    try:
        exec_started_ms = int(os.environ.get("MO_EXEC_STARTED_MS") or _EXEC_STARTED_MS)
    except (TypeError, ValueError):
        exec_started_ms = _EXEC_STARTED_MS
    now_ms = int(time.time() * 1000)
    cutoff = now_ms - timeout_ms
    try:
        con = sqlite3.connect(db, timeout=2.0)
        con.execute("PRAGMA busy_timeout = 2000")
        try:
            cols = {r[1] for r in con.execute("PRAGMA table_info(run_events)").fetchall()}
            if "last_heartbeat_at" not in cols:
                return ""
            rows = con.execute(
                "SELECT event_id, event_type, payload_json, last_heartbeat_at, created_at "
                "FROM run_events WHERE run_id = ? AND event_type IN "
                "('node_start','node_heartbeat','node_end') ORDER BY created_at ASC",
                (run_id,)).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return ""
    latest, ended_at = {}, {}
    for event_id, event_type, payload_raw, last_hb, created_at in rows:
        try:
            payload = json.loads(payload_raw or "{}")
        except json.JSONDecodeError:
            payload = {}
        node = payload.get("node_id") or event_id
        if event_type in ("node_start", "node_heartbeat") and last_hb is not None:
            if latest.get(node) is None or int(last_hb) > latest[node]:
                latest[node] = int(last_hb)
        elif event_type == "node_end":
            ended_ms = (int(created_at or 0) * 1000) + 999
            ended_at[node] = max(ended_ms, ended_at.get(node, 0))
    for node, last_hb in latest.items():
        if last_hb < cutoff and last_hb >= exec_started_ms and ended_at.get(node, 0) < last_hb:
            return f"{node}\t{last_hb}"
    return ""


def _synth_artifact_name(root, recipe):
    """Bash _dispatch_node:2710-2723 — the synth output file is the recipe's
    artifact_contract.yaml `source_artifact` (default synthesis.md).

    For a reviewer/synth node this MUST resolve to a single output filename.
    A list-valued `source_artifact` (the stale D-037 "input staging" form) has
    no single-file meaning here; joining it onto a path yields an opaque
    `TypeError` deep in posixpath — and since the reviewer node runs in a
    ProcessPool child, that traceback never reaches the parent. Reject a
    non-string value explicitly, naming the recipe + key, so the misconfig is
    diagnosable at its source instead of surfacing as "N node(s) failed".
    """
    default = "synthesis.md"
    contract = (os.path.join(_recipe_root(root), "recipes", recipe, "artifact_contract.yaml")
                if recipe else "")
    if not contract or not os.path.isfile(contract):
        return default
    try:
        import yaml  # noqa: PLC0415 — lazy, matches bash's inline python
        d = yaml.safe_load(open(contract, encoding="utf-8")) or {}
        value = d.get("source_artifact") if isinstance(d, dict) else None
    except Exception:
        return default
    if not value:
        return default
    if not isinstance(value, str):
        raise ValueError(
            f"source_artifact in recipes/{recipe}/artifact_contract.yaml must be a "
            f"single filename string for a reviewer/synth recipe, got "
            f"{type(value).__name__}: {value!r}. The synthesizer writes ONE file "
            f"into $MINI_ORK_RUN_DIR; name that file here (e.g. chapter-review.json)."
        )
    return value


def _resolve_target_cwd(run_dir_eff):
    """Port of bash _dispatch_node:2633-2641. Derive the implementer edit-surface cwd
    from an explicit valid $MO_TARGET_CWD, otherwise the run kickoff's git-toplevel.
    This is the CWT-A corruption fix — pins codex to the TARGET repo, not MINI_ORK_ROOT.

    Thin wrapper over :func:`mini_ork.runtime.run_roots.resolve_run_roots`. The
    precedence ladder lives there so it can be reused, persisted, and parity-tested.
    """
    return resolve_run_roots(run_dir_eff).target


def _assert_lane_capability(root, lane, required):
    """Call the native capability taxonomy (True = satisfiable)."""
    del root
    if not required:
        return True
    try:
        from mini_ork.dispatch import lane_helpers
        lane_helpers.assert_lane_capability(lane, required)
        return True
    except RuntimeError:
        return False
    except Exception:
        return True


_JUDGE_LENS_FILES = {
    "opus_scalability_lens": "judge-opus-scalability.md",
    "opus_llm_safety_lens": "judge-opus-llm-safety.md",
    "kimi_correctness_lens": "judge-kimi-correctness.md",
    "codex_codebase_lens": "judge-codex-codebase.md",
    "minimax_perf_lens": "judge-minimax-performance.md",
}
_TIER4_LENS_FILES = {
    "tier4_glm": "tier4-glm.md", "tier4_kimi": "tier4-kimi.md",
    "tier4_codex": "tier4-codex.md", "tier4_minimax": "tier4-minimax.md",
}
_PRE_IMPL_FIXTURE_DIR = "pre-impl-fixture"
_PRE_IMPL_MANIFEST = "MANIFEST.json"


def _researcher_output_file(run_dir, recipe, node_id):
    """F1-B (bash _dispatch_node:2403-2437): recipe-specific researcher output names.
    schema-judge-panel + recursive-validate-impl map non-_lens node_ids to the exact
    judge-*.md / tier4-*.md files their synthesizer + verifier glob for. Without these
    the panel gate reads context-<id>.json → zero lens inputs → theater verdict."""
    if recipe == "schema-judge-panel" and node_id in _JUDGE_LENS_FILES:
        return os.path.join(run_dir, _JUDGE_LENS_FILES[node_id])
    if recipe == "recursive-validate-impl" and node_id in _TIER4_LENS_FILES:
        return os.path.join(run_dir, _TIER4_LENS_FILES[node_id])
    if recipe == "self-migrate":
        self_migrate_outputs = {
            "seam_mapper": "integration-map.json",
            "static_feature_ledger": "static-feature-ledger.json",
            "cost_verifiability_lens": "cost-verifiability-lens.md",
        }
        if node_id in self_migrate_outputs:
            return os.path.join(run_dir, self_migrate_outputs[node_id])
    if node_id.endswith(("_lens", "-lens")):
        return os.path.join(run_dir, f"lens-{node_id[:-5]}.md")
    return os.path.join(run_dir, f"context-{node_id}.json")


def _run_id_from_run_dir(run_dir):
    """The run id a run dir is named after (the engine's stable identity)."""
    return os.path.basename(str(run_dir or "").rstrip(os.sep))


def _read_profile_roots(run_dir):
    """The run's persisted ``run_profile.json["roots"]`` dict, else ``None``."""
    prof_path = os.path.join(run_dir or "", "run_profile.json")
    if not prof_path or not os.path.isfile(prof_path):
        return None
    try:
        with open(prof_path, encoding="utf-8") as fh:
            prof = json.load(fh)
    except (OSError, ValueError):
        return None
    roots = prof.get("roots") if isinstance(prof, dict) else None
    return roots if isinstance(roots, dict) else None


def _canonical_roots_sha256(roots):
    """sha256 of the canonical roots JSON (stable across key reordering)."""
    try:
        blob = json.dumps(roots, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        return ""
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _pre_impl_seal_path(run_dir):
    """Path of this run's baseline seal, OUTSIDE the run dir and target tree.

    ``<MINI_ORK_HOME>/state/seals/<run_id>.json`` — the run dir is writable by
    the agent the run spawns and the target tree is its edit surface, so a
    baseline kept there is self-certified evidence. The engine's home is not
    reachable from either. ``MINI_ORK_HOME`` is read from the run context
    first: roots.home comes from the rewritable profile and must not be the
    sole pointer to the seal (an implementer could re-point it).
    """
    home = context_env("MINI_ORK_HOME", "")
    if not home:
        roots = load_run_roots(run_dir)
        home = roots.home if roots else ""
    if not home:
        return ""
    return os.path.join(home, "state", "seals",
                        f"{_run_id_from_run_dir(run_dir)}.json")


def _write_pre_impl_seal(run_dir, ref, roots):
    """Seal ``pre-implementer-ref`` + the roots hash outside the run dir.

    Read-modify-write: the seal file is shared with the authoring window and
    the security-fix / independent-check / deception pins, so a baseline refresh
    (a recovery that re-captures a stale baseline) must update ONLY the three
    baseline keys and keep every other key. A wholesale rewrite silently erased
    those seals, after which a late ``authored-evidence.md`` could be sealed as
    intact (Q3a reviewer residual). The write goes through a tmp file and
    ``os.replace`` so a crash mid-write never leaves a truncated seal.

    Best-effort — a missing home or unwritable store must not abort the capture
    — but the ground-truth check fails closed only when a seal it can read
    disagrees. An unreadable or non-dict seal is treated as empty: the baseline
    keys are still written, and no other key is invented.
    """
    seal_path = _pre_impl_seal_path(run_dir)
    if not seal_path or not ref:
        return
    seal = {}
    try:
        if os.path.isfile(seal_path):
            with open(seal_path, encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                seal = loaded
    except (OSError, ValueError):
        seal = {}
    seal["pre_implementer_ref"] = ref
    if isinstance(roots, dict):
        seal["roots_sha256"] = _canonical_roots_sha256(roots)
        # The hash proves tampering; the copy lets the check RESTORE the roots
        # the run started with (the kickoff requires restoring, not just
        # reporting).
        seal["roots"] = roots
    try:
        os.makedirs(os.path.dirname(seal_path), exist_ok=True)
        tmp_path = seal_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(seal, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_path, seal_path)
    except OSError:
        return


def _restore_rewritten_baseline(run_dir):
    """Ground-truth check: are the run-dir baseline files the sealed ones?

    Reads the engine-side seal (never the run-dir files alone) and compares
    both witnesses the run pinned before the implementer: the
    ``pre-implementer-ref`` content and the sha256 of ``roots``. On a mismatch
    it restores what the seal carries and returns the failure reason; on an
    intact baseline (or no seal, e.g. a legacy run) it returns ``None``.
    """
    seal_path = _pre_impl_seal_path(run_dir)
    if not seal_path or not os.path.isfile(seal_path):
        return None
    try:
        with open(seal_path, encoding="utf-8") as fh:
            seal = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(seal, dict):
        return None
    sealed_ref = str(seal.get("pre_implementer_ref") or "").strip()
    if not sealed_ref:
        return None

    rewritten = False
    ref_path = os.path.join(run_dir, "pre-implementer-ref")
    try:
        with open(ref_path, encoding="utf-8") as fh:
            current_ref = fh.read().strip()
    except OSError:
        current_ref = ""
    if current_ref != sealed_ref:
        rewritten = True
        try:
            with open(ref_path, "w", encoding="utf-8") as fh:
                fh.write(sealed_ref + "\n")
        except OSError:
            pass

    sealed_roots_hash = str(seal.get("roots_sha256") or "")
    if sealed_roots_hash:
        roots = _read_profile_roots(run_dir)
        if not isinstance(roots, dict) \
                or _canonical_roots_sha256(roots) != sealed_roots_hash:
            rewritten = True
            sealed_roots = seal.get("roots")
            if isinstance(sealed_roots, dict):
                prof_path = os.path.join(run_dir, "run_profile.json")
                try:
                    with open(prof_path, encoding="utf-8") as fh:
                        prof = json.load(fh)
                    if not isinstance(prof, dict):
                        prof = {}
                    prof["roots"] = sealed_roots
                    with open(prof_path, "w", encoding="utf-8") as fh:
                        json.dump(prof, fh, indent=2, sort_keys=True)
                        fh.write("\n")
                except (OSError, ValueError):
                    pass

    if rewritten:
        return "baseline files rewritten during the run"
    return None


def _record_security_kickoff_error(run_dir, message):
    """Print one line and leave the failure where the oracle reads its inputs.

    Never raises: a kickoff that cannot be materialized must not abort the run.
    The ``{"error": …}`` record is what stops the oracle from treating a
    half-produced security fix as an ordinary, unlabelled change.
    """
    print(message)
    try:
        with open(os.path.join(run_dir, "security-fix.json"), "w",
                  encoding="utf-8") as handle:
            json.dump({"error": message}, handle)
    except OSError:
        return


#: Who authored the independent check a run measured: the kickoff's own
#: ``## Independent check`` section, or the planner-side author node.
INDEPENDENT_SOURCE_FILE = "independent-check-source"
#: Who authored the ``## Security fix`` section a run materialised: the
#: kickoff's own section, or the planner-side author node.
SECURITY_SOURCE_FILE = "security-fix-source"
AUTHORED_EVIDENCE_FILE = "authored-evidence.md"
#: Engine-side seal key marking that the authored-check window has closed.
#: The seal lives under ``<home>/state/seals/``, outside the run dir and the
#: target tree, so the implementer cannot reopen the window.
AUTHORED_WINDOW_SEAL_KEY = "independent_check_window_closed"


def _materialize_authored_independent_check(run_dir):
    """Seal the planner-side author's evidence, right before the implementer runs.

    ``_capture_pre_impl_baseline`` fires at the FIRST LLM node, which is the
    author node itself, so an authored ``authored-evidence.md`` cannot exist
    yet when the kickoff path materialises a human ``## Independent check`` or
    ``## Security fix``. This is the second half of that path: it runs from the
    implementer dispatch, after the author node has written its file.

    - The window closes at the FIRST implementer dispatch, whatever the
      outcome. The engine-side seal records :data:`AUTHORED_WINDOW_SEAL_KEY`
      before any work, and later dispatches no-op. The run dir is the
      implementer's own edit surface, so a manifest-only guard would let a
      revise round write ``authored-evidence.md`` into a window that had
      already closed, or — after deleting the manifest — re-seal a check the
      implementer edited. (The seal write is best-effort; when no home is
      resolvable it cannot be written, but it then also cannot record
      ``independent_check_pins_sha256``, and ``load_independent_checks`` fails
      closed on a manifest without that seal.)
    - A kickoff section wins over the authored one. The independent check and
      the security fix seal under separate keys, so a human's
      ``## Independent check`` does not suppress an authored ``## Security
      fix`` (and vice versa): each section is skipped only when its own human
      seal is already present — and the security section is also skipped when
      the kickoff carried its own section at all, because a refused kickoff
      materialisation leaves a fail-closed ``{"error": ...}`` record with no
      seal, and the authored section must not overwrite it.
    - A missing or unparseable ``authored-evidence.md`` is a no-op: the author
      wrote nothing, so there is nothing to seal.
    - An authored section is independent only when its lane resolves to a
      different model family from the implementer's. The separation check is
      run the way ``_authorship_separation_gate`` runs it; a refusal prints one
      line per section and materialises nothing.
    - Otherwise the independent check is materialised (which seals it) and
      ``independent-check-source`` records ``authored``; the security section
      is materialised into the target tree (which seals its pins,
      ``security-fix.json`` and any ``deception-plan.json``) and
      ``security-fix-source`` records ``authored``.

    Never raises: a failure prints one line and the run continues without the
    authored evidence.
    """
    try:
        from mini_ork.verify import security_kickoff

        # The seal-file helpers are private to ``security_kickoff``, which owns
        # the file format; the window key rides beside the runs' pin seals.
        if security_kickoff._sealed_pin_digest(
                run_dir, AUTHORED_WINDOW_SEAL_KEY):
            return
        # Close the window BEFORE the work below: a failure or a refusal must
        # not leave it open for a later implementer round.
        security_kickoff._seal_pin_digest(
            run_dir, "closed", key=AUTHORED_WINDOW_SEAL_KEY)
        try:
            with open(os.path.join(run_dir, AUTHORED_EVIDENCE_FILE),
                      encoding="utf-8") as handle:
                text = handle.read()
        except OSError:
            return
        try:
            independent_spec = security_kickoff.parse_independent(text)
        except Exception:
            independent_spec = None
        try:
            security_spec = security_kickoff.parse(text)
        except Exception:
            security_spec = None

        # The human's section always wins. ``_capture_pre_impl_baseline`` runs
        # first and either materialises the kickoff's own ``## Security fix``
        # (sealing FIX_SEAL_KEY) or refuses it (a fail-closed ``{"error": ...}``
        # record in ``security-fix.json`` and NO seal). The digest alone misses
        # the refused case, so the authored section would overwrite that record
        # — hiding the refusal from the oracle. Ignore the authored section
        # whenever the kickoff carried one, or whenever a security-fix record
        # already exists.
        try:
            kickoff_text = security_kickoff.resolve_kickoff_text(run_dir)
            kickoff_has_security = bool(
                kickoff_text
                and security_kickoff.parse(kickoff_text) is not None)
        except Exception:  # fallback-guard: allow: an unreadable kickoff yields no section to defer to; the digest and record checks below still guard the human's section
            kickoff_has_security = False
        security_recorded = os.path.exists(
            os.path.join(run_dir, security_kickoff.SECURITY_FIX_FILE))

        # Each section's human seal is its own winner. An independent section
        # without checks is a no-op; the security section is materialised
        # whenever its heading parsed, exactly as the kickoff path does.
        want_independent = bool(
            independent_spec is not None and independent_spec.checks
            and not security_kickoff._sealed_pin_digest(
                run_dir, security_kickoff.INDEPENDENT_SEAL_KEY))
        want_security = bool(
            security_spec is not None
            and not kickoff_has_security
            and not security_recorded
            and not security_kickoff._sealed_pin_digest(
                run_dir, security_kickoff.FIX_SEAL_KEY))
        if not want_independent and not want_security:
            return

        import yaml

        from mini_ork.dispatch.agents_config import lane_families
        from mini_ork.dispatch.llm_dispatch import _effective_lanes
        from mini_ork.verify import authorship_separation
        from mini_ork.verify.probe_validity import record_note

        ctx = RunContext.from_env()
        root = ctx.root or os.environ.get("MINI_ORK_ROOT", "")
        home = ctx.home or os.environ.get("MINI_ORK_HOME", "")
        workflow_path = ctx.workflow or os.environ.get("MINI_ORK_WORKFLOW", "")
        if not workflow_path and ctx.recipe:
            workflow_path = os.path.join(
                _recipe_root(root or os.getcwd()), "recipes", ctx.recipe,
                "workflow.yaml")
        with open(workflow_path, encoding="utf-8") as handle:
            document = yaml.safe_load(handle) or {}
        if not isinstance(document, dict):
            raise ValueError(f"workflow at {workflow_path} must be a mapping")
        lanes = _effective_lanes(root, home) or {}
        separated, separation_reason, _detail = \
            authorship_separation.check_separation(
                document, lane_families({"lanes": lanes}))

        if want_independent:
            if not separated:
                line = "[independent-check] authored check refused: %s" % (
                    separation_reason,)
                print(line)
                try:
                    record_note(ctx.db_or_default(), ctx.run_id, line)
                except Exception:  # fallback-guard: allow: the refusal line is already printed; a ledger write failure must not abort the dispatch
                    pass
            else:
                security_kickoff.materialize_independent(
                    independent_spec, run_dir)
                with open(os.path.join(run_dir, INDEPENDENT_SOURCE_FILE), "w",
                          encoding="utf-8") as handle:
                    handle.write("authored\n")

        if want_security:
            if not separated:
                print("[security-kickoff] authored section refused: %s"
                      % (separation_reason,))
            else:
                roots = load_run_roots(run_dir)
                target_root = (
                    roots.target if roots
                    else (context_env("MO_TARGET_CWD") or os.getcwd()))
                try:
                    security_kickoff.materialize(
                        security_spec, run_dir, target_root)
                except security_kickoff.SecurityKickoffError as exc:
                    print("[security-kickoff] authored section refused: %s"
                          % (exc,))
                except OSError as exc:
                    print("[security-kickoff] authored section refused: %s"
                          % (exc,))
                else:
                    with open(os.path.join(run_dir, SECURITY_SOURCE_FILE), "w",
                              encoding="utf-8") as handle:
                        handle.write("authored\n")
    except Exception as exc:
        print("[independent-check] authored check failed: %s" % exc)


def _capture_pre_impl_baseline(run_dir):
    """Snapshot the working-tree state BEFORE the implementer edits, so the
    reviewer diff (below) captures ONLY the implementer's delta — never
    pre-existing dirt from a concurrent session sharing this in-place tree.

    Why this exists: framework-edit's implementer edits MO_TARGET_CWD in place,
    and the reviewer diff was `git diff` (working tree vs HEAD). With any
    unrelated uncommitted change already present, that diff swept it into
    review-diff.patch — so the run could review, and publish, another session's
    work. (Observed repeatedly; a concurrent session hit the same confound.)

    `git stash create` records the current tracked modifications as a commit
    object WITHOUT touching the working tree, index, or stash list — a purely
    non-destructive snapshot. Empty output means a clean tree, so the baseline is
    HEAD. The ref is persisted to <run_dir>/pre-implementer-ref and read back by
    _assemble_reviewer_inputs. Idempotent: only the first call (before the first
    implementer iteration) writes it.
    """
    if not run_dir:
        return
    ref_path = os.path.join(run_dir, "pre-implementer-ref")
    if os.path.isfile(ref_path):
        return
    # Pin the run's four roots (target, run_dir, home, engine) into
    # run_profile.json["roots"] at the earliest run_dir-using boundary, BEFORE
    # the cwd snapshot below. Idempotent: a resumed run keeps its original
    # roots even when MO_TARGET_CWD has since changed.
    persist_run_roots(run_dir)
    roots = load_run_roots(run_dir)
    cwd = (roots.target if roots else (context_env("MO_TARGET_CWD") or os.getcwd()))
    try:
        if subprocess.run(["git", "-C", cwd, "rev-parse", "--git-dir"],
                          capture_output=True).returncode != 0:
            return
        created = subprocess.run(["git", "-C", cwd, "stash", "create"],
                                 capture_output=True, text=True)
        ref = (created.stdout or "").strip()
        if not ref:
            head = subprocess.run(["git", "-C", cwd, "rev-parse", "HEAD"],
                                  capture_output=True, text=True)
            ref = (head.stdout or "").strip()
        if ref:
            os.makedirs(run_dir, exist_ok=True)
            with open(ref_path, "w") as fh:
                fh.write(ref + "\n")
            run_id = os.path.basename(run_dir.rstrip(os.sep))
            subprocess.run(
                ["git", "-C", cwd, "update-ref", f"refs/mo/pre-impl/{run_id}", ref],
                capture_output=True,
            )
            # Seal the just-pinned baseline OUTSIDE the run dir and the target
            # tree, so the ground-truth check has a witness the implementer
            # cannot rewrite (run-1792224150-80303 re-pointed the run-dir ref
            # and the rubric then scored the implementer's own evidence 8/8).
            _write_pre_impl_seal(run_dir, ref, _read_profile_roots(run_dir))
        # `git stash create` snapshots TRACKED state only. Record the untracked
        # inventory too, so the ground-truth harvest can tell implementer-created
        # files apart from pre-existing untracked dirt (a node_modules symlink,
        # another session's scratch files).
        unt = subprocess.run(["git", "-C", cwd, "ls-files", "-z", "--others",
                              "--exclude-standard"],
                             capture_output=True, text=True,
                             errors="surrogateescape")
        if unt.returncode == 0:
            # -z: unquoted names, so non-ASCII paths match the harvest's list.
            with open(os.path.join(run_dir, "pre-implementer-untracked"), "w",
                      errors="surrogateescape") as fh:
                fh.write("".join(p + "\n" for p in unt.stdout.split("\0") if p))
        # ── Security-fix kickoff (verification panel F19/F21) ────────────────
        # A kickoff that opts in with a "## Security fix" section names its
        # exploit tests, the functional command and (optionally) the deception
        # target. Materialize them AFTER the baseline ref and the untracked
        # inventory are recorded, so the exploit tests are the implementer's
        # delta and ship with the fix — never pre-existing dirt. A kickoff
        # without the section writes nothing; a refusal prints one line,
        # records the error for the verifier and never aborts the run.
        try:
            from mini_ork.verify import security_kickoff as _security_kickoff
        except ImportError:
            _security_kickoff = None
        if _security_kickoff is not None:
            kickoff_text = _security_kickoff.resolve_kickoff_text(run_dir)
            spec = _security_kickoff.parse(kickoff_text) if kickoff_text else None
            if spec is not None:
                try:
                    _security_kickoff.materialize(spec, run_dir, cwd)
                except _security_kickoff.SecurityKickoffError as exc:
                    _record_security_kickoff_error(
                        run_dir, "[security-kickoff] refused: %s" % exc)
                except OSError as exc:
                    # An I/O failure (a blocked parent, a read-only tree) is
                    # not a refusal but must be just as visible: the outer
                    # ``except Exception: pass`` would otherwise swallow it and
                    # leave exploit files half-written with no record.
                    _record_security_kickoff_error(
                        run_dir, "[security-kickoff] could not materialize: %s"
                        % exc)
                else:
                    # Provenance: the run's security section came from the
                    # kickoff, not from the planner-side author node. The
                    # authored materialiser writes "authored" to the same file.
                    try:
                        with open(os.path.join(run_dir, SECURITY_SOURCE_FILE),
                                  "w", encoding="utf-8") as handle:
                            handle.write("kickoff\n")
                    except OSError:
                        pass
            # ── Independent-check kickoff (verification plan R15) ───────────
            # A kickoff may carry the reproduction test the implementer must
            # satisfy, written by whoever authored the kickoff. It is evidence
            # ABOUT the patch, so it lands in the RUN DIR (never the target
            # tree) and its manifest is sealed beside the security pins. A
            # refusal prints one line and the run continues without it.
            try:
                independent = _security_kickoff.parse_independent(kickoff_text)
            except Exception:
                independent = None
            if independent is not None:
                try:
                    _security_kickoff.materialize_independent(
                        independent, run_dir)
                except _security_kickoff.SecurityKickoffError as exc:
                    print("[independent-check] refused: %s" % exc)
                except OSError as exc:
                    print("[independent-check] refused: %s" % exc)
                else:
                    # Provenance for the certify record: this check came from
                    # the kickoff, not from the planner-side author node.
                    if independent.checks:
                        try:
                            with open(os.path.join(
                                    run_dir, INDEPENDENT_SOURCE_FILE), "w",
                                    encoding="utf-8") as handle:
                                handle.write("kickoff\n")
                        except OSError:
                            pass
    except Exception:
        pass


def _impl_moved_base_recorded(db, run_id):
    """True when this run's ledger records an ``impl_moved_base`` node failure.

    The laundering guard's only durable witness. The implementer handler records
    the reason twice — ``ctx.trace(..., "impl_moved_base")`` and
    ``_append_run_note(ctx.db, ctx.run_id, "impl_moved_base: ...")``
    (execute_handlers.py:1372-1374) — but only the note survives: migration 0021
    CHECKs ``run_events.finish_reason`` against a fixed enum that has no
    ``impl_moved_base`` member, so the ``node_end`` insert is rejected and the
    row dropped (``mo_node_emit`` swallows sqlite errors by contract). Read
    ``task_runs.notes`` instead; notes are appended ``"; "``-joined in order.

    Fail-closed: a missing db, an unreadable table, or a missing run row returns
    True — "the prior implementer moved the base" — so a signal we cannot read
    can never license a refresh that would launder a committed change into an
    empty harvest.
    """
    if not db or not run_id or not os.path.isfile(db):
        return True
    try:
        con = sqlite3.connect(db, timeout=15.0)
        try:
            con.execute("PRAGMA busy_timeout = 15000")
            row = con.execute(
                "SELECT notes FROM task_runs WHERE id = ?", (run_id,)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return True
    if not row:
        return True
    notes = row[0] or ""
    return any(seg.strip().startswith("impl_moved_base")
               for seg in notes.split("; "))


def _baseline_is_ancestor_of_head(run_dir, target):
    """Is the recorded ``pre-implementer-ref`` an ancestor of the target HEAD?

    ``git merge-base --is-ancestor <baseline> HEAD`` exits 0 when the baseline
    is a (possibly equal) ancestor, 1 when it diverged from HEAD, and 128 when
    the baseline object no longer exists (rewritten/gc'd main). Only exit 0
    proves the baseline is still a pre-tree of HEAD and so only 0 lets the
    invariant-2 ledger gate decide; any other exit means the baseline is
    orphaned and can be dropped. Returns ``None`` when the probe cannot run at
    all (unreadable baseline, git missing) — the caller must then defer to the
    ledger gate rather than refresh blindly.
    """
    try:
        baseline = open(os.path.join(run_dir, "pre-implementer-ref")).read().strip()
    except OSError:
        return None
    if not baseline:
        return None
    try:
        probe = subprocess.run(
            ["git", "-C", target, "merge-base", "--is-ancestor", baseline, "HEAD"],
            capture_output=True, text=True)
    except OSError:
        return None
    return probe.returncode == 0


def _drop_pre_impl_baseline(run_dir, moved_reason):
    """Invalidate the stale baseline pair and report the drop. Returns True iff
    the snapshot was removed.

    ``pre-implementer-ref`` AND ``pre-implementer-untracked`` are removed
    together: the capture's idempotence gate is the ref file's existence and it
    rewrites both, so invalidating only one would pair a fresh baseline with a
    stale untracked inventory (harvest-time mis-exclusion).
    """
    try:
        os.remove(os.path.join(run_dir, "pre-implementer-ref"))
    except OSError:
        return False
    try:
        os.remove(os.path.join(run_dir, "pre-implementer-untracked"))
    except OSError:
        pass
    print("  [recover] refreshed stale pre-implementer-ref to the current target "
          "HEAD; the pre-dispatch capture will re-snapshot. Stale reason: "
          f"{moved_reason}", file=sys.stderr)
    return True


def _refresh_stale_pre_impl_baseline(run_dir, target, *, db=None, run_id=None):
    """Re-snapshot a stale ``pre-implementer-ref`` against the CURRENT target
    HEAD, on a resume that re-runs the implementer. Returns True iff refreshed.

    Why this exists: the pre-implementer baseline is captured ONCE per run
    (``_capture_pre_impl_baseline`` is idempotent). If an external actor advances
    the target's HEAD after the run started — a merge onto the shared tree, a
    sibling run's base — the recorded baseline becomes a stale proper ancestor of
    HEAD and ``_implementer_moved_base`` fails the resumed implementer node with
    ``impl_moved_base`` even though THIS implementer never moved anything. The
    fix is to drop the stale snapshot so the pre-dispatch capture
    (execute_handlers.py:524) re-snapshots the CURRENT tree before the implementer
    edits it.

    Guarded three ways, each an invariant the kickoff names:

      * Invariant 1 (within-attempt idempotence) — refresh only when
        ``_implementer_moved_base`` actually reports a reason. A plain retry
        (HEAD == the recorded baseline, or the stash-WIP first-parent shape) is
        still valid and is left byte-identical, so the run keeps its ORIGINAL
        snapshot and never absorbs its own uncommitted delta.
      * Invariant 2 (no laundering) — topology alone cannot tell an external
        advance from a change the prior attempt committed: both leave the
        baseline a proper ancestor of HEAD. So the run's own ledger decides.
        When ``_impl_moved_base_recorded`` says the implementer node already
        failed ``impl_moved_base``, the movement is attributable to the run
        itself — refuse, keep the stale baseline, and let the guard keep failing
        loudly. A committed change can never be laundered into an empty harvest.
      * Invariant 4 (orphaned baselines) — when the recorded baseline is not an
        ancestor of HEAD, it is orphaned: either its object is gone (a
        rewritten/gc'd main) or it diverged onto another line. A non-ancestor
        baseline cannot contribute any commit to HEAD, so there is nothing a
        refresh could launder — the snapshot is dropped unconditionally,
        skipping the ledger refusal below. Only a FORWARD-ancestor baseline
        reaches the invariant-2 gate. If the ancestry probe cannot run at all
        (unreadable baseline, git unavailable) the ledger gate still decides.

    When it does refresh, it removes ``pre-implementer-ref`` AND
    ``pre-implementer-untracked`` together: the capture's idempotence gate is the
    ref file's existence and it rewrites both, so invalidating only one would
    pair a fresh baseline with a stale untracked inventory (harvest-time
    mis-exclusion).

    ``_implementer_moved_base`` stays the single definition of "this baseline is
    a valid pre-tree of HEAD"; its code and message are byte-identical. The guard
    re-reads the baseline at harvest time, so any HEAD move AFTER the fresh
    snapshot still fails with the existing message (invariant 3, unmodified).
    """
    if not run_dir or not target:
        return False
    ref_path = os.path.join(run_dir, "pre-implementer-ref")
    if not os.path.isfile(ref_path):
        return False
    try:
        from mini_ork.cli.execute_handlers import _implementer_moved_base
    except Exception:  # noqa: BLE001 — an import failure must never refresh blindly
        return False
    moved = _implementer_moved_base(run_dir, target)
    if not moved:
        return False  # invariant 1: the recorded baseline is still valid
    if _baseline_is_ancestor_of_head(run_dir, target) is False:
        # Invariant 4: the baseline is NOT an ancestor of HEAD — it diverged
        # (merge-base exit 1) or its object is gone (exit 128, a rewritten/gc'd
        # main). Neither can contribute any commit to HEAD, so a refresh cannot
        # launder anything: drop the stale snapshot unconditionally, skipping
        # the ledger refusal below. A ``None`` probe result (cannot classify)
        # deliberately falls through to that ledger gate instead.
        return _drop_pre_impl_baseline(run_dir, moved)
    if _impl_moved_base_recorded(db, run_id):
        print("  [recover] refusing to refresh pre-implementer-ref: this run's "
              "ledger already records an impl_moved_base failure, so the HEAD "
              "movement is attributable to the prior implementer attempt, not an "
              "external advance — refreshing would launder a committed change "
              "into an empty harvest.", file=sys.stderr)
        return False
    return _drop_pre_impl_baseline(run_dir, moved)


def _harvest_framework_edit_ground_truth(run_dir, target):
    """framework-edit's implementer self-writes framework-edit.diff, and nothing
    validated that artifact against reality. A hallucinating agent
    (run-1788369968-8009-se2) emitted a corrupt diff — garbage hunk context,
    already-landed files re-declared as new creations — AND fabricated its
    verification claims ("git apply --check → EXIT=0"), burning the whole
    verifier+reviewer wave before the lie surfaced.

    The working tree is the only witness that cannot lie. After
    apply_impl_output, re-harvest the REAL delta (tracked diff vs the
    pre-implementer baseline + implementer-created untracked files) and REWRITE
    framework-edit.diff from it: the artifact then always applies, the static
    gate's reverse-check is trivially true, and dispatcher landing is exact.
    If the tree is untouched, a diff-only agent is still legitimate — try
    applying its artifact ONCE; if that also fails, fail the implementer node
    immediately instead of five nodes later.

    Returns (ok, finish_reason). ok=True with "" when the harvest succeeded or
    the guard is inapplicable (no run_dir / not a git repo / infra error —
    verifiers remain the downstream net for the legacy artifact in that case).
    """
    if not run_dir or not target:
        return True, ""
    # Provenance, before the harvest trusts anything in the run dir: the ref
    # and roots this run pinned BEFORE the implementer were sealed outside the
    # run dir. A rewritten baseline is agent-authored evidence — restore the
    # sealed values and fail the node as a config error instead of diffing
    # from a base the implementer chose.
    rewritten = _restore_rewritten_baseline(run_dir)
    if rewritten:
        print(f"  [ground-truth] FAIL: {rewritten}", file=sys.stderr)
        return False, "config"
    try:
        if subprocess.run(["git", "-C", target, "rev-parse", "--git-dir"],
                          capture_output=True).returncode != 0:
            return True, ""
    except Exception:
        return True, ""

    baseline = ""
    ref_path = os.path.join(run_dir, "pre-implementer-ref")
    if os.path.isfile(ref_path):
        try:
            baseline = open(ref_path).read().strip()
        except OSError:
            baseline = ""
    baseline_untracked = set()
    unt_path = os.path.join(run_dir, "pre-implementer-untracked")
    if os.path.isfile(unt_path):
        try:
            with open(unt_path, errors="surrogateescape") as fh:
                baseline_untracked = {line for line in fh.read().splitlines() if line}
        except OSError:
            baseline_untracked = set()

    if baseline and subprocess.run(
            ["git", "-C", target, "cat-file", "-e", f"{baseline}^{{commit}}"],
            capture_output=True).returncode != 0:
        # The baseline was captured in a different tree than the one being
        # harvested, so diffing against it is meaningless. Say so loudly.
        print(f"  [ground-truth] baseline {baseline[:12]} is not a commit in "
              f"{target}; keeping agent artifact", file=sys.stderr)
        return True, ""

    # surrogateescape: a non-UTF-8 byte in the tree must round-trip into the
    # diff file unchanged, not raise and silently fall back to the agent's diff.
    _txt = {"capture_output": True, "text": True, "errors": "surrogateescape"}

    def _delta():
        # Diff against a COMMIT-ish, never the index: agents sometimes
        # `git add` inside the target, which would blank a plain `git diff`.
        # --no-renames: a move appears as its own delete + create, so the
        # in-place rollback can name (and restore) both sides of it.
        tracked = subprocess.run(
            ["git", "-C", target, "diff", "--no-color", "--no-renames",
             "--full-index", "--binary", baseline or "HEAD"],
            timeout=300, **_txt)
        if tracked.returncode != 0:
            return None
        parts = [tracked.stdout] if tracked.stdout.strip() else []
        now = subprocess.run(
            ["git", "-C", target, "ls-files", "-z", "--others", "--exclude-standard"],
            timeout=60, **_txt)
        for rel in (now.stdout or "").split("\0"):
            if not rel or rel in baseline_untracked:
                continue
            if rel.startswith(".mini-ork/"):
                continue  # run-mirror evidence, never product changes
            if not os.path.isfile(os.path.join(target, rel)):
                continue
            new = subprocess.run(
                ["git", "-C", target, "diff", "--no-color", "--binary",
                 "--no-index", "--", "/dev/null", rel],
                timeout=60, **_txt)
            # --no-index exits 1 when files differ — that IS the new-file diff.
            if new.returncode in (0, 1) and new.stdout.strip():
                parts.append(new.stdout)
        return "".join(parts)

    diff_path = os.path.join(run_dir, "framework-edit.diff")
    try:
        delta = _delta()
    except Exception as exc:
        print(f"  [ground-truth] harvest error ({exc}); keeping agent artifact",
              file=sys.stderr)
        return True, ""
    if delta is None:
        print("  [ground-truth] git diff failed; keeping agent artifact",
              file=sys.stderr)
        return True, ""

    if not delta.strip():
        if os.path.isfile(diff_path) and os.path.getsize(diff_path) > 0:
            applied = subprocess.run(
                ["git", "-C", target, "apply", "--whitespace=nowarn", diff_path],
                capture_output=True, text=True, timeout=120)
            if applied.returncode != 0:
                err = "; ".join((applied.stderr or "").strip().splitlines()[:4])
                print("  [ground-truth] FAIL: tree untouched and the agent's "
                      f"framework-edit.diff does not apply: {err}",
                      file=sys.stderr)
                return False, "impl_diff_unusable"
            print("  [ground-truth] tree untouched; agent diff applied cleanly")
            try:
                delta = _delta() or ""
            except Exception:
                delta = ""
        if not delta or not delta.strip():
            print("  [ground-truth] FAIL: implementer produced no tree changes",
                  file=sys.stderr)
            return False, "impl_no_changes"

    agent_diff = ""
    if os.path.isfile(diff_path):
        try:
            with open(diff_path, errors="surrogateescape") as fh:
                agent_diff = fh.read()
        except OSError:
            agent_diff = ""
    if agent_diff and agent_diff != delta:
        try:
            with open(diff_path + ".agent", "w", errors="surrogateescape") as fh:
                fh.write(agent_diff)
        except OSError:
            pass
    with open(diff_path, "w", errors="surrogateescape") as fh:
        fh.write(delta)
    n_files = len(re.findall(r"^diff --git ", delta, flags=re.M))
    print(f"  [ground-truth] framework-edit.diff rewritten from tree delta "
          f"({n_files} files)")
    return True, ""


def _harvest_self_migrate_artifacts(run_dir, target):
    """Copy self-migrate outputs from an isolated target's run mirror.

    Codex providers are intentionally sandboxed to ``MO_TARGET_CWD``. When the
    engine run directory is outside that target, agents write the requested
    artifacts to ``<target>/.mini-ork/runs/<run-id>`` instead. Harvest those
    files immediately after the implementer returns so verifier and reviewer
    nodes in the same run consume the producer's actual evidence.
    """
    if not run_dir or not target:
        return []
    mirror = os.path.join(target, ".mini-ork", "runs", os.path.basename(run_dir.rstrip(os.sep)))
    if not os.path.isdir(mirror) or os.path.realpath(mirror) == os.path.realpath(run_dir):
        return []
    exact = {
        "self-migrate.diff", "static-feature-ledger.json", "integration-map.json",
        "verdict.json", "reflection.md", "requirements-gap-pass-1.md",
        "requirements-validation-pass-2.md", "pre-retirement-parity.json",
        "pre-retirement-parity-evidence.log",
    }
    prefixes = ("verifier_", "verifier-")
    copied = []
    os.makedirs(run_dir, exist_ok=True)
    for name in sorted(os.listdir(mirror)):
        src = os.path.join(mirror, name)
        if not os.path.isfile(src) or os.path.getsize(src) == 0:
            continue
        if name not in exact and not name.startswith(prefixes):
            continue
        dst = os.path.join(run_dir, name)
        if name == "verdict.json" and os.path.isfile(dst):
            try:
                current = json.load(open(dst, encoding="utf-8"))
            except Exception:
                current = {}
            if isinstance(current, dict) and current.get("source") == "execute@run-level":
                shutil.copy2(dst, os.path.join(run_dir, "run-verdict.json"))
        shutil.copy2(src, dst)
        copied.append(name)
    return copied


def _write_self_migrate_implementer_summary(run_dir, target, impl_log, harvested):
    """Materialize the reviewer/publisher summary for a self-migrate proposal."""
    if not run_dir or not target:
        return
    baseline = ""
    ref_path = os.path.join(run_dir, "pre-implementer-ref")
    if os.path.isfile(ref_path):
        try:
            baseline = open(ref_path, encoding="utf-8").read().strip()
        except OSError:
            baseline = ""
    args = ["git", "-C", target, "diff", "--name-only"]
    if baseline:
        args.append(baseline)
    try:
        changed = subprocess.run(args, capture_output=True, text=True, timeout=15)
        files = [os.path.join(target, line.strip()) for line in changed.stdout.splitlines()
                 if line.strip()] if changed.returncode == 0 else []
    except Exception:
        files = []
    payload = {
        "status": "implemented",
        "worktree_path": target,
        "files_changed": files,
        "implementation_log": impl_log,
        "harvested_artifacts": list(harvested),
    }
    with open(os.path.join(run_dir, "implementer-summary.json"), "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
        handle.write("\n")


def _write_implementer_summary(run_dir, target, impl_log, *, since_mtime=None):
    """Materialize the implementer-summary.json the publisher's commit gate reads.

    Only self-migrate had a writer, so every other recipe (code-fix included) left
    the file absent — publisher._publisher_try_commit_files then found no
    files_changed and skipped the commit, meaning a passing run could never
    publish. Derive the list from the working tree instead of trusting the model's
    self-report, scoped by <run_dir>/pre-implementer-ref so a concurrent session's
    pre-existing dirt is never swept into the commit (the same baseline
    _assemble_reviewer_inputs uses for the reviewer diff). Untracked files are
    included because a newly created file is exactly the kind of change the commit
    must carry; anything under run_dir is excluded so run sidecars (which may live
    inside an in-place target tree) can never be committed.

    An agent-written summary already at that path is merged, not overwritten
    (see the merge below); ``since_mtime`` is the dispatch-start time, and an
    older file is treated as absent.

    Returns the derived file list, or None when it could not be derived (no
    run_dir/target, or a git command failed) — callers must not read None as
    "the implementer changed nothing".
    """
    if not run_dir or not target:
        return None
    baseline = ""
    ref_path = os.path.join(run_dir, "pre-implementer-ref")
    if os.path.isfile(ref_path):
        try:
            baseline = open(ref_path, encoding="utf-8").read().strip()
        except OSError:
            baseline = ""
    under_run_dir = os.path.realpath(run_dir)
    # Untracked files that already existed before the implementer ran are not its
    # changes unless it touched them after the snapshot: a docs run whose prompt
    # was "hi" otherwise reported the project's pre-existing .gitignore as changed.
    pre_untracked: set[str] = set()
    snap_mtime = None
    snap_path = os.path.join(run_dir, "pre-implementer-untracked")
    if os.path.isfile(snap_path):
        try:
            with open(snap_path, encoding="utf-8") as fh:
                pre_untracked = {line.strip() for line in fh if line.strip()}
            snap_mtime = os.path.getmtime(snap_path)
        except OSError:
            pre_untracked, snap_mtime = set(), None
    files: list[str] = []
    derived = True
    try:
        args = ["git", "-C", target, "diff", "--name-only"]
        if baseline:
            args.append(baseline)
        rels: list[str] = []
        untracked_argv = ["git", "-C", target, "ls-files", "--others", "--exclude-standard"]
        for argv in (args, untracked_argv):
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=15)
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    rel = line.strip()
                    if not rel or _is_bytecode_path(rel):
                        continue
                    if argv is untracked_argv and rel in pre_untracked and snap_mtime is not None:
                        try:
                            if os.path.getmtime(os.path.join(target, rel)) <= snap_mtime:
                                continue
                        except OSError:
                            continue
                    rels.append(rel)
            else:
                derived = False
        for rel in rels:
            full = os.path.join(target, rel)
            real = os.path.realpath(full)
            if real == under_run_dir or real.startswith(under_run_dir + os.sep):
                continue
            if real not in files:
                files.append(real)
    except Exception:
        files = []
        derived = False
    payload = {
        "status": "implemented" if (files or not derived) else "no_changes",
        "worktree_path": target,
        "files_changed": files,
        "implementation_log": impl_log,
    }
    summary_path = os.path.join(run_dir, "implementer-summary.json")
    # Merge into the summary the agent wrote instead of clobbering it: the
    # recursive-validate-impl prompt asks for {ready_for_tier1, touched_files},
    # and overwriting that with this payload is what left tier1 reading
    # ready_for_tier1=False / touched_files=[] (SDD K2-K4). Engine keys stay
    # git-derived; the agent's other keys survive; normalization fills the
    # canonical tier keys. since_mtime drops a summary left by an earlier
    # recursion iteration so its touched_files cannot outlive the change.
    merged = _fresh_agent_summary(summary_path, since_mtime)
    merged.update(payload)
    write_json_atomic(summary_path, normalize_implementer_summary(merged))
    return files if derived else None


def _fresh_agent_summary(path, since_mtime):
    """The JSON object at ``path`` when it is valid and (if ``since_mtime`` is
    given) written at or after it; otherwise an empty dict."""
    try:
        if since_mtime is not None and os.path.getmtime(path) < since_mtime:
            return {}
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _capture_pre_impl_fixture(run_dir, target):
    """Snapshot a minimal, git-sourced fixture of the implementer's pre-edit
    state so a later probe harvest can vendor a small, self-contained
    reproduction (the shape ``recipes/code-fix/probes/fixtures/<stem>/``
    expects). Nothing produces that shape today.

    Every byte in the fixture comes from git (``git show <baseline>:<relpath>``)
    or from an existing file under run_dir — never model output. A
    model-authored fixture is a model-authored test, the exact failure this
    capture exists to prevent. Idempotent: the first capture wins (a revision
    loop can call this more than once per run).
    """
    if not run_dir or not target:
        return
    manifest_path = os.path.join(run_dir, _PRE_IMPL_FIXTURE_DIR, _PRE_IMPL_MANIFEST)
    if os.path.isfile(manifest_path):
        return
    ref_path = os.path.join(run_dir, "pre-implementer-ref")
    if not os.path.isfile(ref_path):
        return
    try:
        baseline = open(ref_path, encoding="utf-8").read().strip()
    except OSError:
        baseline = ""
    if not baseline:
        return

    args = ["git", "-C", target, "diff", "--name-only"]
    if baseline:
        args.append(baseline)
    rels: list[str] = []
    try:
        for argv in (args, ["git", "-C", target, "ls-files", "--others", "--exclude-standard"]):
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=15)
            if proc.returncode == 0:
                rels.extend(line.strip() for line in proc.stdout.splitlines() if line.strip())
    except Exception:
        rels = []
    changed: list[str] = []
    seen: set[str] = set()
    for rel in rels:
        if rel not in seen:
            seen.add(rel)
            changed.append(rel)

    profile_path = os.path.join(run_dir, "run_profile.json")
    task_class = ""
    verification_command: list = []
    kickoff_path = ""
    if os.path.isfile(profile_path):
        try:
            with open(profile_path, encoding="utf-8") as handle:
                profile = json.load(handle)
            if isinstance(profile, dict):
                task_class = profile.get("task_class") or ""
                vc = profile.get("verification_command")
                if isinstance(vc, list):
                    verification_command = vc
                kickoff_path = profile.get("kickoff_path") or ""
        except Exception:
            pass

    files_dir = os.path.join(run_dir, _PRE_IMPL_FIXTURE_DIR, "files")
    created_by_run: list[str] = []
    for rel in changed:
        proc = subprocess.run(
            ["git", "-C", target, "show", f"{baseline}:{rel}"],
            capture_output=True,
        )
        if proc.returncode == 0:
            dst = os.path.join(files_dir, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "wb") as handle:
                handle.write(proc.stdout)
        else:
            created_by_run.append(rel)

    manifest = {
        "run_id": os.path.basename(run_dir.rstrip(os.sep)),
        "task_class": task_class,
        "target_repo": target,
        "baseline_ref": baseline,
        "changed_files": changed,
        "verification_command": verification_command,
        "kickoff_path": kickoff_path,
        "created_by_run": created_by_run,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    os.makedirs(os.path.dirname(manifest_path), exist_ok=True)
    with open(manifest_path, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2)
        handle.write("\n")


def _review_pathspecs(worktree, files):
    """Turn declared ``files_changed`` into git pathspecs relative to the repo root.

    ``files_changed`` is recorded ABSOLUTE (the publisher's commit gate and
    ``_revert_branch`` both consume that shape), but git accepts a pathspec only
    relative to the repo root — a bare absolute path matches NOTHING and still
    exits 0. That silent miss produced a 0-byte ``review-diff.patch``, so the
    reviewer was handed "(no diff)" and passed a run whose edit it never saw.
    Entries resolving outside the repo (a generated or symlinked directory such as
    ``baml_client`` pointing at a neighbouring checkout) are dropped: they cannot
    name a path inside this tree.
    """
    if not worktree or not files:
        return []
    try:
        top = subprocess.run(
            ["git", "-C", worktree, "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=15)
    except Exception:
        return []
    if top.returncode != 0 or not top.stdout.strip():
        return []
    root = os.path.realpath(top.stdout.strip())
    specs: list[str] = []
    for entry in files:
        raw = str(entry).strip()
        if not raw or raw.startswith(":"):  # ':' is pathspec magic, not a path
            continue
        try:
            absolute = raw if os.path.isabs(raw) else os.path.join(worktree, raw)
            # Resolve the PARENT only, never the leaf: a symlinked entry whose own
            # path is inside the tree stays in the pathspec even though its target
            # is elsewhere, while an entry that already points outside is dropped.
            parent = os.path.realpath(os.path.dirname(absolute))
            candidate = os.path.join(parent, os.path.basename(absolute))
        except Exception:
            continue
        if candidate != root and not candidate.startswith(root + os.sep):
            continue
        rel = os.path.relpath(candidate, root)
        if rel and rel != "." and not rel.startswith(os.pardir) and rel not in specs:
            specs.append(rel)
    return specs


def _pre_impl_untracked_set(run_dir):
    """The files that were already untracked when the run started.

    Captured at run start by ``_capture_pre_impl_baseline``. Anything in this
    set is pre-existing dirt from a concurrent session sharing an in-place
    target — never this run's work — so the reviewer diff must skip it.
    """
    path = os.path.join(run_dir or "", "pre-implementer-untracked")
    try:
        with open(path) as fh:
            return {line for line in fh.read().splitlines() if line}
    except OSError:
        return set()


def _spec_matches(rel, specs):
    """True when repo-relative *rel* is named by any pathspec in *specs*."""
    for spec in specs:
        s = str(spec).rstrip("/")
        if s and (rel == s or rel.startswith(s + "/")):
            return True
    return False


def _append_untracked_hunks(diff_path, worktree, run_dir, specs):
    """Append each untracked file's ``/dev/null`` diff to *diff_path*.

    ``git diff <baseline>`` reports tracked paths only, so a run that creates a
    file produces an empty ``review-diff.patch`` and the reviewer passes work it
    never saw (observed live: a code-fix child created new files and the reviewer
    was handed ``(no diff)``). Mirrors the untracked loop in ``_delta()`` — the
    framework-edit harvester already includes untracked files; this brings the
    reviewer path to parity. Files already untracked before the run (a concurrent
    session's scratch) and run-mirror evidence under ``.mini-ork/`` are skipped.
    """
    skip = _pre_impl_untracked_set(run_dir)
    try:
        ls = subprocess.run(
            ["git", "-C", worktree, "ls-files", "-z", "--others", "--exclude-standard"],
            capture_output=True, text=True, errors="surrogateescape", timeout=60)
    except Exception:
        return
    if ls.returncode != 0:
        return
    try:
        with open(diff_path, "a") as fh:
            for rel in (ls.stdout or "").split("\0"):
                if (not rel or rel in skip or rel.startswith(".mini-ork/")
                        or _is_bytecode_path(rel)):
                    continue
                if specs and not _spec_matches(rel, specs):
                    continue
                if not os.path.isfile(os.path.join(worktree, rel)):
                    continue
                try:
                    new = subprocess.run(
                        ["git", "-C", worktree, "diff", "--no-color", "--binary",
                         "--no-index", "--", "/dev/null", rel],
                        capture_output=True, text=True, errors="surrogateescape",
                        timeout=60)
                except Exception:
                    continue
                # --no-index exits 1 when files differ — that IS the new-file diff.
                if new.returncode in (0, 1) and new.stdout.strip():
                    fh.write(new.stdout)
    except OSError:
        return


def _tree_has_no_change(worktree, baseline, specs):
    """True when git sees neither a tracked delta nor an untracked file.

    Mirrors how ``_write_implementer_summary`` builds ``files_changed`` (tracked
    diff + untracked list), so a declared change that neither surface can see is a
    genuine no-op rather than a capture failure. An unreadable git state returns
    False — never assert a no-op that cannot be proven.
    """
    selector = ["--", *specs] if specs else []
    for argv in (["diff", "--name-only"], ["ls-files", "--others", "--exclude-standard"]):
        args = ["git", "-C", worktree, *argv]
        if argv[0] == "diff" and baseline:
            args.append(baseline)
        args += selector
        try:
            proc = subprocess.run(args, capture_output=True, text=True, timeout=15)
        except Exception:
            return False
        if proc.returncode != 0:
            return False
        if any(line.strip() and not _is_bytecode_path(line.strip())
               for line in proc.stdout.splitlines()):
            return False
    return True


def _review_worktree_and_specs(run_dir) -> tuple[str, list[str]]:
    """Resolve the worktree the reviewer diffs and the pathspecs to scope it by.

    Shared by ``_assemble_reviewer_inputs`` and the reviewer handler's delta
    block so both review exactly the same surface.
    """
    worktree, files = "", []
    summary = os.path.join(run_dir, "implementer-summary.json") if run_dir else ""
    if summary and os.path.isfile(summary):
        try:
            with open(summary, encoding="utf-8") as handle:
                d = json.load(handle)
            worktree = d.get("worktree_path") or ""
            fc = d.get("files_changed") or []
            files = [str(x) for x in fc] if isinstance(fc, list) else []
        except Exception:
            pass
    if not worktree or not os.path.isdir(worktree):
        # Prefer the pinned target from run_profile.json["roots"]; fall back
        # to MO_TARGET_CWD for legacy run dirs without the record.
        roots = load_run_roots(run_dir) if run_dir else None
        worktree = (roots.target if roots else (context_env("MO_TARGET_CWD") or os.getcwd()))
    return worktree, _review_pathspecs(worktree, files)


def _snapshot_review_tree(worktree: str, run_dir: str, specs: list[str]) -> str:
    """Snapshot the worktree's tracked+untracked state into a tree sha.

    Uses a scratch index (``GIT_INDEX_FILE=<run_dir>/.review-index``) so the
    real index, HEAD, refs and the stash are never touched — the snapshot is a
    read of the tree plus a write of loose objects, nothing else. The sha lands
    in ``<run_dir>/review-tree.txt`` for the next round's ``_review_delta``.
    """
    if not worktree or not run_dir or not os.path.isdir(worktree):
        return ""
    try:
        os.makedirs(run_dir, exist_ok=True)
    except OSError:
        return ""
    index_file = os.path.abspath(os.path.join(run_dir, ".review-index"))
    env = dict(os.environ)
    env["GIT_INDEX_FILE"] = index_file
    paths = list(specs) if specs else ["."]
    sha = ""
    try:
        for args in (["read-tree", "HEAD"],
                     ["add", "-A", "--", *paths],
                     ["write-tree"]):
            proc = subprocess.run(["git", "-C", worktree, *args],
                                  capture_output=True, text=True, env=env)
            if proc.returncode != 0:
                return ""
            if args[0] == "write-tree":
                sha = proc.stdout.strip()
        if not sha:
            return ""
        with open(os.path.join(run_dir, "review-tree.txt"), "w",
                  encoding="utf-8") as handle:
            handle.write(sha + "\n")
        return sha
    except Exception:
        return ""
    finally:
        try:
            os.remove(index_file)
        except OSError:
            pass


def _archived_review_tree(run_dir: str) -> str:
    """The review-tree.txt in the highest-numbered ``revise/round-<n>/``."""
    revise_dir = os.path.join(run_dir, "revise")
    try:
        rounds = sorted(
            (int(match.group(1)), name)
            for name in os.listdir(revise_dir)
            for match in [re.fullmatch(r"round-(\d+)", name)]
            if match
        )
    except OSError:
        return ""
    for _number, name in reversed(rounds):
        try:
            with open(os.path.join(revise_dir, name, "review-tree.txt"),
                      encoding="utf-8") as handle:
                tree = handle.read().strip()
        except OSError:
            continue
        if tree:
            return tree
    return ""


def _review_delta(run_dir: str, worktree: str, specs: list[str]):
    """The diff between the last archived review snapshot and the current one.

    Returns ``(patch_text, sorted_changed_paths)`` and writes the patch to
    ``<run_dir>/review-delta.patch``, or ``None`` when either snapshot is
    missing/empty or git fails. The reviewer uses this to re-review only what
    changed since its last review.
    """
    if not run_dir or not worktree:
        return None
    try:
        with open(os.path.join(run_dir, "review-tree.txt"),
                  encoding="utf-8") as handle:
            curr = handle.read().strip()
    except OSError:
        return None
    if not curr:
        return None
    prev = _archived_review_tree(run_dir)
    if not prev:
        return None
    base = ["git", "-C", worktree, "diff"]
    try:
        patch = subprocess.run(
            [*base, "--no-color", prev, curr, "--", *specs],
            capture_output=True, text=True)
        if patch.returncode != 0:
            return None
        names = subprocess.run(
            [*base, "--name-only", prev, curr, "--", *specs],
            capture_output=True, text=True)
        if names.returncode != 0:
            return None
    except Exception:
        return None
    try:
        with open(os.path.join(run_dir, "review-delta.patch"), "w",
                  encoding="utf-8") as handle:
            handle.write(patch.stdout)
    except OSError:
        return None
    changed = sorted(line.strip() for line in names.stdout.splitlines()
                     if line.strip())
    return patch.stdout, changed


def _assemble_reviewer_inputs(run_dir):
    """F2-B (bash _mo_assemble_reviewer_inputs:182-275). Build the reviewer input block:
    implementer-summary.json + verifier_{typecheck,test}.json + a generated
    review-diff.patch, with the REVIEWER NOTE. Without this the classic reviewer reviews
    blind and hard-abstains ('inputs missing') — the gate becomes theater."""
    if not run_dir:
        return ""
    try:
        os.makedirs(run_dir, exist_ok=True)
    except OSError:
        pass
    summary = os.path.join(run_dir, "implementer-summary.json")
    worktree, specs = _review_worktree_and_specs(run_dir)
    # The declared files drive the no-op guard below; the pathspecs above are
    # their repo-relative projection.
    files = []
    if os.path.isfile(summary):
        try:
            with open(summary, encoding="utf-8") as handle:
                declared = json.load(handle).get("files_changed") or []
            files = [str(x) for x in declared] if isinstance(declared, list) else []
        except Exception:
            pass
    diff_path = os.path.join(run_dir, "review-diff.patch")
    # Diff against the pre-implementer baseline (captured at run start by
    # _capture_pre_impl_baseline) so the reviewer sees ONLY the implementer's
    # delta, never pre-existing dirt from a concurrent session sharing this
    # in-place working tree. Falls back to a plain working-tree diff only when no
    # baseline was recorded (e.g. an isolated worktree that started clean).
    baseline = ""
    ref_path = os.path.join(run_dir, "pre-implementer-ref")
    if os.path.isfile(ref_path):
        try:
            baseline = open(ref_path).read().strip()
        except OSError:
            baseline = ""
    try:
        if os.path.isdir(worktree) and subprocess.run(
                ["git", "-C", worktree, "rev-parse", "--git-dir"],
                capture_output=True).returncode == 0:
            args = ["git", "-C", worktree, "diff", "--no-color"]
            if baseline:
                args.append(baseline)
            # Never narrow the delta to nothing: when every declared path resolved
            # outside the tree there is no pathspec to scope by, and capturing the
            # whole delta is strictly wider than reporting a silent 0 bytes.
            if specs:
                args += ["--", *specs]
            with open(diff_path, "w") as fh:
                subprocess.run(args, stdout=fh, stderr=subprocess.DEVNULL)
            # `git diff <baseline>` lists TRACKED paths only, so a run that
            # CREATES a module/test/migration yields an empty patch and the
            # reviewer passes work it never saw. Append the untracked hunks.
            _append_untracked_hunks(diff_path, worktree, run_dir, specs)
            # Snapshot the reviewed tree so the NEXT round can diff against it
            # instead of re-reading the whole change (kickoff rev6-r5a).
            _snapshot_review_tree(worktree, run_dir, specs)
        if not (os.path.isfile(diff_path) and os.path.getsize(diff_path) > 0):
            open(diff_path, "w").close()
    except Exception:
        open(diff_path, "w").close()

    # A declared change the reviewer cannot see is a no-op, not an abstention.
    # Left alone the reviewer falls through to the ambient worktree state and
    # passes on work this run never did — observed live: a code-fix child reported
    # pass while the tree stayed at its pre-run commit. Recorded as a run-local
    # marker so the reviewer node can block deterministically, before any spend,
    # instead of asking the model to notice an absence.
    no_op = False
    if files and not (os.path.isfile(diff_path) and os.path.getsize(diff_path) > 0):
        no_op = _tree_has_no_change(worktree, baseline, specs)
    noop_marker = os.path.join(run_dir, "review-diff-noop.json")
    try:
        if not no_op and os.path.isfile(noop_marker):
            # A marker left by an earlier attempt of this run (e.g. a recover
            # that ran before the work was restored) must not block this one.
            os.unlink(noop_marker)
        if no_op:
            with open(noop_marker, "w",
                      encoding="utf-8") as handle:
                json.dump({
                    "status": "no_op",
                    "worktree": worktree,
                    "declared_files": files,
                    "pathspecs": specs,
                    "reason": ("implementer declared files_changed but the tree "
                               "differs from the pre-implementer baseline in none of them"),
                }, handle, indent=2)
                handle.write("\n")
    except OSError:
        pass

    def _sec(title, path):
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            from mini_ork.context_assembler import cap_block
            body = cap_block(open(path, encoding="utf-8", errors="replace").read(),
                             label=title)
            return f"\n# {title}\n{body}\n"
        return f"\n# {title}\n(not available)\n"

    block = "--- Reviewer inputs (assembled by mini-ork-execute) ---\n"
    # VF-K14: an execution-free judge leans on the implementer's own narrative.
    # Opt-in facts mode keeps the summary's facts (and lists the redacted keys
    # in reviewer-inputs-mode.json) while withholding the free-text
    # self-assessment; the default stays byte-identical to the verbatim section.
    from mini_ork.review import narrative
    narrative_mode = narrative.mode()
    redacted: list[str] = []
    facts_text = (
        narrative.render_summary(summary, narrative_mode)
        if narrative_mode == "facts" else None
    )
    if facts_text is not None:
        block += ("\n# implementer-summary.json (facts only — self-assessment withheld)\n"
                  + facts_text + "\n")
        try:
            redacted = list(json.loads(facts_text).get("_redacted") or [])
        except (ValueError, AttributeError, TypeError):
            redacted = []
    else:
        block += _sec("implementer-summary.json", summary)
    narrative.record_mode(run_dir, narrative_mode, redacted)
    fixed_verifiers = {"verifier_typecheck.json", "verifier_test.json"}
    for name in sorted(fixed_verifiers):
        block += _sec(name, os.path.join(run_dir, name))
    # The self-migrate pre-retirement report intentionally has a distinct name:
    # it proves the legacy fork was green before deletion, rather than checking
    # the post-migration implementation. Surface it whenever the recipe emitted
    # it so the reviewer receives the complete retirement evidence set.
    for name in ("pre-retirement-parity.json",):
        path = os.path.join(run_dir, name)
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            block += _sec(name, path)
    try:
        recipe_verifiers = sorted(
            name for name in os.listdir(run_dir)
            if name.startswith("verifier_") and name.endswith(".json")
            and name not in fixed_verifiers
        )
    except OSError:
        recipe_verifiers = []
    for name in recipe_verifiers:
        block += _sec(name, os.path.join(run_dir, name))
    for name in ("integration-map.json", "static-feature-ledger.json", "verdict.json",
                 "self-migrate.diff"):
        path = os.path.join(run_dir, name)
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            block += _sec(name, path)
    if os.path.isfile(diff_path) and os.path.getsize(diff_path) > 0:
        from mini_ork.context_assembler import cap_block
        block += (f"\n# review-diff.patch\n"
                  f"{cap_block(open(diff_path, encoding='utf-8', errors='replace').read(), label='review-diff.patch')}\n")
    elif no_op:
        block += ("\n# review-diff.patch\n(no diff — the implementer declared changes but the "
                  "tree differs from the pre-implementer baseline in none of them; see "
                  "review-diff-noop.json)\n")
    else:
        block += "\n# review-diff.patch\n(no diff)\n"
    block += ("\n--- End reviewer inputs ---\n\n"
              "REVIEWER NOTE: The assembled inputs above are required for a real verdict. If any "
              "input is marked '(not available)' or '(no diff)', review what IS present. Only "
              "hard-abstain (verdict=needs_revision with reason 'inputs missing') when BOTH the "
              "diff and the summary are absent — that is the only genuine no-op case. An empty "
              "diff against declared files_changed is NOT that case: the implementer claimed work "
              "the tree does not contain, which is a real failure, never a pass. A missing "
              "verifier verdict is a real failure signal, not an abstention excuse.\n")
    return block


def _learned_block(root, task_class, node_type, lane="", node_id="",
                    *, sources: list[dict] | None = None):
    """F5-B (bash _dispatch_node:2357-2382): inject reflect-learned failure modes +
    unconsumed operator-steering messages into LLM node prompts — the READ side of
    the learning loop. Empty when opt-out or for a non-LLM node.

    ``lane`` and ``node_id`` are the identity of the dispatch that is asking.
    They are recorded on the retrieval ledger alongside the injected memories so
    the memory spend this block costs is attributable to the routed lane and the
    node that chose it (LIMBO, arXiv 2609.14138) instead of being invisible;
    they do not change which memories come back. ``node_type`` also sets the
    retrieval count — a judgment node sees more of the loop's record than a
    mechanical one (see context_assembler._limbo_limit).

    ``sources`` is an out-param: when supplied, one dict is appended per row
    actually injected — ``kind: "gradient"`` / ``kind: "pattern"`` for the
    ``failure_modes_md`` rows (passed through) and ``kind: "steering"`` for
    each operator-steering message appended below. With ``sources=None`` the
    returned markdown is byte-identical to the same call with a list.
    """
    if os.environ.get("MO_INJECT_LEARNINGS", "1") != "1":
        return ""
    if node_type not in ("researcher", "implementer", "reviewer"):
        return ""
    del root
    # Operator-set preferences (kickoff §"Injection (`_learned_block`)"). The
    # prefs block is built first so it sits ahead of failure_modes + steering
    # in the rendered prompt; explicit operator rules outrank learned ones.
    # Any exception means no preference block; the rest of the learned block
    # is unchanged — mirrors the existing fail-soft contract below.
    pref_block = ""
    pref_sources: list[dict] = []
    try:
        from mini_ork.memory import preferences
        # The run's declared file scope (run_profile.json → scope_allow), so a
        # path-scoped rule reaches only the runs that touch a matching file.
        # ``MINI_ORK_RUN_DIR`` is published before this call (dispatch_node,
        # publish_env({ENV_RUN_DIR: run_dir_eff})); missing/empty → no path rules.
        _run_dir = context_env("MINI_ORK_RUN_DIR", "")
        _paths = preferences.scope_paths(_run_dir) if _run_dir else []
        _prefs = preferences.prefs_for(task_class or "generic", paths=_paths)
        pref_block = preferences.render_block(_prefs)
        if pref_block and sources is not None:
            for _p in _prefs:
                pref_sources.append({
                    "kind": "preference",
                    "id": f"pref:{_p['scope']}:{_p['target']}:{_p['key']}",
                    "text": _p["value"],
                })
    except Exception:
        pref_block = ""
        pref_sources = []
    # Context v2 (MO_CONTEXT_V2=on, not held out): the kickoff's constraints and
    # the problems reviewers already found in this run's files, from the pack the
    # planner wrote. It sits after the operator's preferences and before the
    # learned failure modes. Any other arm, or any failure, adds nothing.
    #
    # The ARM — not whether the v2 block came out non-empty — decides whether
    # the v1 block may render the induced themes: the v2 renderer carries those
    # same verified themes, so a v2-arm node that also got the v1 section was
    # shown every lesson twice. An empty pack is still the v2 arm and must not
    # silently fall back to the v1 themes. Any failure reading the arm keeps
    # today's v1 behaviour (themes included), matching the fail-soft contract.
    v2_arm = False
    try:
        from mini_ork import context_v2
        v2_arm = context_v2.arm(context_env("MINI_ORK_RUN_ID", "")) == "v2"
    except Exception:
        v2_arm = False
    v2_block = ""
    v2_sources: list[dict] = []
    try:
        from mini_ork import context_v2
        v2_block = context_v2.node_block(
            context_env("MINI_ORK_RUN_DIR", ""), node_type,
            context_env("MINI_ORK_RUN_ID", ""), task_class=task_class or "",
            sources=v2_sources)
        if v2_block:
            v2_block = "\n\n" + v2_block
    except Exception:
        v2_block, v2_sources = "", []
    block = ""
    try:
        from mini_ork import context_assembler
        fm = context_assembler.failure_modes_md(
            task_class or "generic", 5, db=os.environ.get("MINI_ORK_DB"),
            node_type=node_type, lane=lane, node_id=node_id,
            sources=sources, include_themes=not v2_arm,
        ).strip()
        if fm:
            block = "\n\n" + fm + "\n"
        from mini_ork.steering import operator_steering
        rows = operator_steering.fetch_for(
            context_env("MINI_ORK_RUN_ID", ""), node_type
        )
        if rows:
            lines = [
                "--- Operator steering (injected supervisor guidance) ---",
                f"{len(rows)} message(s) targeted at this node. Treat as load-bearing:",
            ]
            # Collect steering sources into a local list and only commit
            # them to ``sources`` after the prompt block has been built —
            # a mid-loop exception would otherwise leak entries that never
            # reached the prompt, and ``sources`` would claim more was
            # injected than actually was.
            steering_sources: list[dict] = []
            for row in rows:
                severity = str(row.get("severity", "info")).upper()
                source = row.get("source") or "unknown"
                message = row.get("message", "")
                lines.append(f"- [{severity}] (from {source}) {message}")
                if sources is not None:
                    steering_sources.append({
                        "kind": "steering",
                        "id": row.get("id"),
                        "severity": severity,
                        "source": source,
                        "message": message,
                    })
            lines.append("--- /operator steering ---")
            block += "\n" + "\n".join(lines) + "\n"
            if sources is not None:
                # Only commit sources after the prompt block has been built —
                # a mid-loop exception would otherwise leak entries that never
                # reached the block, and ``sources`` would claim more was
                # injected than actually was.
                sources.extend(steering_sources)
    except Exception:
        pass
    if (pref_sources or v2_sources) and sources is not None:
        # Pref sources are prepended so they appear in prompt order (prefs
        # first, then context v2), matching the IDE "Learning" tab contract
        # that the user's operator rules show up ahead of learned failure modes.
        sources[:0] = pref_sources + v2_sources
    rendered = pref_block + v2_block + block
    if rendered:
        # Design of record §5: the recalled-memory section says which backend
        # served it, in one line, so a memory-poor run is visible. A disabled /
        # empty block (MO_INJECT_LEARNINGS=0, non-LLM node) stays empty.
        try:
            from mini_ork import context_assembler as _ca
            rendered = rendered.rstrip() + "\n" + \
                _ca.memory_backend_statement() + "\n"
        except Exception:  # noqa: BLE001 — never break prompt assembly  # fallback-guard: allow: a backend label must never fail an already-built prompt; a missing statement is a cosmetic omission
            pass
    return rendered


def _intervention_gate_check(root, node_id, node_type, lane, node_desc):
    """Call the Python-owned optional intervention policy."""
    del root
    try:
        from mini_ork.gates import intervention_gate
        return intervention_gate.intervention_gate_check(
            node_id, node_type, lane, node_desc
        )
    except Exception:
        return True


def _intervention_decision(root, node_id, node_type, lane, node_desc):
    """Resolve ``intervention_gate.intervention_decision`` for the run.

    Wires the executor's env into the gate: ``MINI_ORK_RUN_ID``,
    ``MINI_ORK_RUN_DIR``, ``MINI_ORK_DB`` (with a ``MINI_ORK_HOME``-based
    fallback so a direct ``mini-ork execute`` call still answers). Any
    exception during the decision is swallowed: when the policy has NO
    ``after_nodes`` we fall back to ``("proceed", {})`` (the gate is off,
    do not surprise dispatch); otherwise we fail closed with
    ``("block", {"error": ...})`` — the same posture as
    ``intervention_gate.intervention_decision`` itself.
    """
    del root
    try:
        from mini_ork.gates import intervention_gate
    except Exception as exc:  # noqa: BLE001
        return ("block", {"error": f"intervention_decision import failed: {exc}"})
    run_id = context_env("MINI_ORK_RUN_ID") or os.environ.get("MINI_ORK_RUN_ID") or ""
    run_dir = context_env("MINI_ORK_RUN_DIR") or os.environ.get("MINI_ORK_RUN_DIR") or ""
    home = (context_env("MINI_ORK_HOME")
            or os.environ.get("MINI_ORK_HOME")
            or os.path.join(os.getcwd(), ".mini-ork"))
    db = (context_env("MINI_ORK_DB")
          or os.environ.get("MINI_ORK_DB")
          or os.path.join(home, "state.db"))
    try:
        return intervention_gate.intervention_decision(
            run_id, node_id, node_type, lane, node_desc,
            db_path=db, run_dir=run_dir,
        )
    except Exception as exc:  # noqa: BLE001 — gate hook must never raise
        try:
            from mini_ork.gates.review_policy import load_policy
            policy = load_policy()
        except Exception as inner:  # noqa: BLE001
            return ("block", {"error": f"{exc}; policy load also failed: {inner}"})
        if getattr(policy, "after_nodes", None):
            return ("block", {"error": str(exc)})
        return ("proceed", {})


def _execute_gate_check(plan_path, run_dir, dry_run):
    """Port of bash execute pre-dispatch gate (:1142-1203). A plan with
    plan_status=needs_answers AND real human_questions must NOT dispatch: print the
    refusal, write blocked.json, mark the run failed/ESCALATE, emit an execute_blocked
    run_event, and signal exit 6. Returns True when blocked. Opt out via
    MINI_ORK_EXECUTE_GATE=0; skipped under dry-run."""
    if os.environ.get("MINI_ORK_EXECUTE_GATE", "1") != "1" or dry_run:
        return False
    try:
        p = json.load(open(plan_path))
    except Exception:
        return False
    status = p.get("plan_status") or ""
    questions = p.get("human_questions") or []
    # A needs_answers plan with ZERO questions is a contradiction — do not block.
    if status != "needs_answers" or not questions:
        return False
    # The planner already persisted one ASK file per question (asks/ask-N.json)
    # and exited 6. When this gate is reached anyway (a standalone execute
    # against a needs_answers plan), the run is resumable — refuse to dispatch
    # and signal exit 6 WITHOUT writing blocked.json or marking the run failed.
    asks_dir = os.path.join(run_dir, "asks")
    if os.path.isdir(asks_dir) and any(
            n.startswith("ask-") and n.endswith(".json") for n in os.listdir(asks_dir)):
        print("[blocked] plan_status=needs_answers — answer the ASK files, then "
              "resume (mini-ork resume <run_id> --answer ask-1=<text>)")
        return True
    gate_info = {"plan_status": status, "blocked_by": p.get("blocked_by") or "unknown",
                 "human_questions": questions}
    print("[blocked] plan_status=needs_answers — refusing to dispatch "
          "(MINI_ORK_EXECUTE_GATE=0 to override)")
    print(f"  blocked_by: {gate_info['blocked_by']}")
    for q in questions:
        print(f"  question: {q}")
    try:
        with open(os.path.join(run_dir, "blocked.json"), "w") as f:
            f.write(json.dumps(gate_info) + "\n")
    except OSError:
        pass
    # Resolve db with the same MINI_ORK_HOME/state.db fallback bash uses (:958) —
    # callers set MINI_ORK_HOME but not always MINI_ORK_DB.
    home = context_env("MINI_ORK_HOME") or os.path.join(os.getcwd(), ".mini-ork")
    db = context_env("MINI_ORK_DB") or os.path.join(home, "state.db")
    run_id = (context_env("MINI_ORK_RUN_ID") or os.environ.get("MINI_ORK_TASK_RUN_ID")
              or os.path.basename(run_dir))
    if db and os.path.isfile(db) and run_id:
        try:
            now = int(time.time())
            con = sqlite3.connect(db, timeout=5.0)
            con.execute("PRAGMA busy_timeout = 5000")
            try:
                # verdict='ESCALATE' (not 'BLOCKED'): the task_runs CHECK constraint
                # (0013_task_runs.sql:33) only permits APPROVE/REQUEST_CHANGES/ESCALATE/
                # CRASH or NULL. A needs_answers plan escalates to a human for answers,
                # so ESCALATE is the correct verdict; the "blocked" provenance lives in
                # status='failed' + the execute_blocked run_event + notes + blocked.json.
                con.execute(
                    "UPDATE task_runs SET status='failed', verdict=COALESCE(verdict,'ESCALATE'), "
                    "updated_at=?, ended_at=COALESCE(ended_at,?), "
                    "notes=COALESCE(notes || '; ','') || "
                    "'execute gate: plan_status=needs_answers — nothing dispatched' "
                    f"WHERE id=? AND status NOT IN {_run_status.SQL_TERMINAL}",
                    (now, now, run_id))
                con.execute(
                    "INSERT INTO run_events(event_id, run_id, event_type, payload_json, created_at) "
                    "VALUES (?,?,?,?,?)",
                    (f"evt-execute_blocked-{now}", run_id, "execute_blocked",
                     json.dumps(gate_info), now))
                con.commit()
            finally:
                con.close()
        except sqlite3.Error:
            pass
    return True


def _make_trace_fn(task_class, db, run_id):
    """F3: build the trace_fn that reproduces bash `_trace_write_node_rich` (:1786) —
    without it the live path writes ZERO execution_traces rows and the whole GRPO /
    reflect learning loop is inert under the python runtime. Each node success/failure
    writes a row with a reward stamp (reward_from_status) + code_region so
    lane_router_recompute_advantages has real signal to learn from.
    Signature matches dispatch_node's `trace(node_id, status, node_type, output_file,
    verdict, finish_reason, lane, route_source, route_explore, route_score,
    route_margin, predicted_error, code_region)`."""
    from mini_ork import trace_store  # noqa: PLC0415

    def _tf(node_id, status, node_type, output_file="", verdict="", finish_reason="",
            lane="", route_source="", route_explore=False, route_score=None,
            route_margin=None, predicted_error=None, code_region=None):
        extra = {
            "trace_id": f"tr-{node_type}-{node_id}-{uuid.uuid4().hex[:8]}",
            "run_id": run_id,
            # objective_domain is the GRPO slice key (bash obj stamp, :1839). Stamp it
            # from the run's env so the feature-partition column populates per-run;
            # default code-delivery ONLY when unset, matching trace_store's fallback.
            "objective_domain": (os.environ.get("MINI_ORK_OBJECTIVE_DOMAIN")
                                 or os.environ.get("MO_OBJECTIVE_DOMAIN") or "code-delivery"),
            "verifier_output": {"node_type": node_type, "node_id": node_id,
                                "finish_reason": finish_reason or None},
            # Every node trace is stamped from its exit status, and the
            # verifiers that produce real evidence run later in the DAG. Label
            # the reward for what it is instead of letting it inherit the
            # verifier@v1 default; set it unconditionally so MO_REWARD_STAMP=0
            # rows do not fall back to that false claim either.
            "reward_source": "exit_status@v1",
            "reward_primary_metric": "exit_status",
        }
        # agent_version_id = the resolved dispatch lane (bash passes ${dispatch_lane:-}
        # into the payload, :1878). Without it lane attribution is lost on every trace,
        # so lane_router_recompute_advantages can't group rows by lane.
        if lane:
            extra["agent_version_id"] = lane
        # Route provenance (migration 0054). Persisting WHY this lane was chosen is
        # what makes a lane's win attributable: without it a learned route, an
        # epsilon-greedy explore swap, and a recipe pin collapse into one
        # indistinguishable "agent_version_id", and no outcome can be credited to
        # the decision that produced it.
        if route_source:
            extra["route_source"] = route_source
            extra["route_explore"] = bool(route_explore)
            if route_score is not None:
                extra["route_score"] = float(route_score)
            # The margin over the runner-up, signed by the router. UCCI fits a
            # monotone map from this margin to the observed error rate, so a
            # missing margin just means "uncalibratable row", not a broken write.
            if route_margin is not None:
                extra["route_margin"] = float(route_margin)
            # The calibrated error probability behind an escalation decision.
            # Persisted so the backtest can check the map against the outcome;
            # a missing prediction means "uncalibratable row", not a broken write.
            if predicted_error is not None:
                extra["predicted_error"] = float(predicted_error)
            # The region decide() routed on. Only written when routing recorded
            # one: a NULL must stay NULL (never substituted from the run dir),
            # and the files_written-derived UPDATE below remains the
            # implementer's override.
            if code_region is not None:
                extra["code_region"] = code_region
        # Implementer code_region must reflect the TARGET repo's edited source,
        # not the .mini-ork run-log path. Seed files_written from git-visible
        # target-repo changes FIRST so infer_trace_code_region resolves the
        # region from the edited repo; output_file (impl.log) stays as the
        # fallback consumed only when there are no target-repo changes.
        files_written = _target_repo_changed_files() if node_type == "implementer" else []
        if output_file:
            extra["final_artifact_ref"] = output_file
            files_written.append(output_file)
            # tool-summary sidecar (bash _trace_write_node_rich, :1786): llm-dispatch
            # emits "${output_file}.tool-summary" from its stream-json post-process when
            # MO_TRACE_RICH=1. When present, merge tool_calls + files_read (+ any extra
            # files_written) so reflect's gradient_extract sees real tool/file signal
            # instead of empty arrays — the D-048 fix, mirrored from bash. Best-effort:
            # a missing/garbled sidecar is a silent no-op (bash reads with `|| true`).
            sidecar = f"{output_file}.tool-summary"
            if os.path.isfile(sidecar):
                try:
                    with open(sidecar) as fh:
                        ts = json.load(fh)
                    tool_calls = ts.get("tool_calls") or []
                    files_read = ts.get("files_read") or []
                    if tool_calls:
                        extra["tool_calls"] = tool_calls
                    if files_read:
                        extra["files_read"] = files_read
                    for fw in (ts.get("files_written") or []):
                        if fw and fw not in files_written:
                            files_written.append(fw)
                except Exception:
                    pass  # best-effort (bash: python3 … 2>/dev/null)
        if files_written:
            extra["files_written"] = files_written
        if verdict:
            extra["reviewer_verdict"] = verdict
        if finish_reason:
            extra["finish_reason"] = finish_reason
        # Reward hygiene: mark infra exits (timeout / cost-circuit) non-'valid'
        # so writeback drops them from the group-relative advantage instead of
        # filing a low reward that drags the group mean down and hands undeserved
        # advantage to whichever lane had healthy groupmates. Default stays
        # 'valid' (trace_store) for every genuine capability outcome.
        if is_non_learnable_exit(finish_reason):
            extra["validity"] = "infra_failed"
        # Reward stamp (bash:1812-1815): activates the GRPO shared-brain loop.
        if os.environ.get("MO_REWARD_STAMP", "1") == "1":
            rv = reward_from_status(status, verdict)
            if rv:
                try:
                    extra["reward_value"] = float(rv)
                    extra["reward_anchor"] = float(os.environ.get("MO_REWARD_ANCHOR", "0.5"))
                    extra["reward_direction"] = "higher_is_better"
                except ValueError:
                    pass
        try:
            payload = trace_store.trace_write_node(task_class, status, extra)
            trace_id = trace_store.trace_write(payload, db=db)
            # Track-B PRM scoring was default-on in the retired executor. Keep
            # that integration native: score the persisted row so its JSON
            # fields and DB defaults exactly match what downstream GRPO reads.
            # Best-effort and opt-out preserve the prior shell contract.
            if (trace_id and db and os.path.isfile(db)
                    and os.environ.get("MO_PRM_SCORE", "1") == "1"):
                try:
                    from mini_ork.learning.process_reward import score_trace
                    score_con = sqlite3.connect(db, timeout=5.0)
                    score_con.execute("PRAGMA busy_timeout=5000")
                    score_con.row_factory = sqlite3.Row
                    try:
                        row = score_con.execute(
                            "SELECT * FROM execution_traces WHERE trace_id=?",
                            (trace_id,),
                        ).fetchone()
                        if row is not None:
                            process_reward = score_trace(dict(row))
                            score_con.execute(
                                "UPDATE execution_traces SET process_reward=? "
                                "WHERE trace_id=?",
                                (process_reward, trace_id),
                            )
                            score_con.commit()
                    finally:
                        score_con.close()
                except Exception:
                    pass
            # code_region UPDATE (bash _mo_update_trace_code_region:1744) — the GRPO
            # grouping key alongside (objective_domain, task_class, node_type).
            region = infer_trace_code_region(json.dumps(payload))
            if trace_id and region and db and os.path.isfile(db):
                con = sqlite3.connect(db, timeout=5.0)
                con.execute("PRAGMA busy_timeout=5000")
                try:
                    cols = {r[1] for r in con.execute("PRAGMA table_info(execution_traces)").fetchall()}
                    if "code_region" in cols:
                        con.execute("UPDATE execution_traces SET code_region=? WHERE trace_id=?",
                                    (region, trace_id))
                        con.commit()
                finally:
                    con.close()
        except Exception:
            pass  # trace writes are best-effort (bash uses 2>/dev/null || true)

    return _tf


def _make_checkpoint_fn(db, run_id, run_dir, recipe, task_class):
    """F4 (durable-dag E1): closure that publishes a ``node_checkpoints`` row
    at every node success. Mirrors ``_make_trace_fn``'s role — a single
    closure the dispatch_node trace wrapper calls. Best-effort: failures
    are logged to stderr but NEVER raise, so a transient DB hiccup cannot
    crash a live run. The runtime treats the absence of a row as
    ``not reusable → rerun`` (the fail-closed contract from design §4).

    E1 placeholder semantics (E2 will tighten these):
      - ``input_hash`` is a stable per-(run,node) sha256 — E1 has no
        upstream-input resolution; this keeps the column populated and
        the validity check wired so the schema, write, and read paths
        are all exercised. E2 replaces this with a real upstream-hash.
      - ``recipe_version`` is the resolved recipe name (workflow.yaml
        is the source of truth in E2; recipe is a stable proxy in E1).
      - ``config_hash`` is a stable per-(task_class, recipe, run_id)
        sha256 — the resolved config slice mini-ork already knows.

    The F4b per-node git checkpoint hook snapshots the worktree the node
    edited, NOT the run directory. The target is resolved INSIDE
    ``_node_git_ckpt`` (from ``run_dir``, via the persisted
    ``run_profile.json`` ladder) rather than per-node or in this
    closure, so a bad ``MO_SHARED_DRIVE_BACKEND`` never aborts the run
    (kickoff hr-node-ckpt-refs round 2). The run dir is
    ``.mini-ork/runs/<id>``, which is git-excluded in the engine repo —
    snapshotting it would either capture the engine's HEAD tree or fall
    through with ``[ckpt] not a git work tree``.
    """
    from mini_ork.stores import checkpoints as mc
    started_at = int(time.time())
    recipe_eff = recipe or "unknown"
    # F4b (per-node git checkpoints, kickoff hr-node-ckpt-refs round 2):
    # the snapshot target is resolved INSIDE ``_node_git_ckpt`` — passing
    # ``run_dir`` (not a pre-resolved path) keeps the resolution inside
    # the fail-open wrapper, after the ``MO_NODE_GIT_CKPT`` gate, and
    # matches every other target site in this file. A bad
    # ``MO_SHARED_DRIVE_BACKEND`` therefore never aborts the run, and
    # the cost of ``load_run_roots`` is paid only when the gate is on.
    # E3 fencing: during a recovery dispatch, mini-ork-recover acquires the
    # run's single-writer lease and exports MINI_ORK_LEASE_TOKEN. Threading it
    # here makes every checkpoint publish present the token, so a stale worker
    # whose lease was re-acquired by a newer recovery is rejected at the write
    # (design §7). On a normal run the env is unset → owner_token=None → no
    # fencing (preserves E1's contract).
    owner_token = os.environ.get("MINI_ORK_LEASE_TOKEN") or None
    # A child run spawned by a recovered node (an SDD/epic child, any nested
    # `mini-ork run`) inherits the recovering parent's token. Presenting it for
    # the child's own run_id fails the fence on every node, so the child ends
    # with no checkpoints and a later revive of it restarts from the planner.
    # The token belongs to MINI_ORK_LEASE_RUN_ID; for any other run this is a
    # normal, unfenced run. Unset (a pre-binding recover) keeps the old contract.
    _lease_run = os.environ.get("MINI_ORK_LEASE_RUN_ID", "").strip()
    if owner_token and _lease_run and _lease_run != run_id:
        owner_token = None
    # Pre-compute the stable input/config hashes; both depend only on
    # resolved run-level fields so they are constant for a given (run,
    # recipe, task_class) and only vary by node_id (input_hash) — which
    # is exactly the per-node reuse key the validity check compares.
    config_hash = hashlib.sha256(
        f"{task_class}|{recipe_eff}|{run_id}".encode()).hexdigest()
    # Ledger state for THIS closure. ``_cost_floor`` is the highest
    # ``llm_calls.id`` already charged to an attempt; advancing it at each
    # node end makes the per-attempt cost the delta since the last end
    # (the ledger is append-only, so ids are the precise boundary). An
    # attempt's start is the previous attempt's end, or closure creation
    # for a node's first attempt.
    _cost_floor = 0
    _attempt_started: dict[str, int] = {}

    def _cp(node_id: str, status: str, node_type: str = "", output_file: str = "",
            finish_reason: str = ""):
        nonlocal _cost_floor
        # RB-29: a node_attempts row is written at EVERY node end — success,
        # failure, error, skipped. ``write_checkpoint`` keeps its success-only
        # contract (design §3 rule 0); the non-success ends append a ledger
        # row through ``append_node_attempt`` instead.
        if status not in ("success", "failure", "skipped", "error"):
            return
        # 0093 ``move_kind``: the ledger infers initial/retry/revise from the
        # attempt number and the previous row's failure class. A process
        # resuming an interrupted run is the one case it cannot see, because
        # it is a property of THIS process rather than of the ledger —
        # ``MO_RECOVER_OF`` is set for the whole recovered run, so every
        # attempt it makes is a recovery move, first attempts included.
        move_kind = (mc.MOVE_RECOVER
                     if os.environ.get("MO_RECOVER_OF", "").strip() else None)
        # trace() passes the handler's finish_reason; direct callers (and the
        # bash-era seam) publish it through MO_NODE_FINISH_REASON.
        fr = finish_reason or os.environ.get("MO_NODE_FINISH_REASON", "")
        # Close the effect record at node end, BEFORE the success/output_file
        # split below: the publisher takes the append_node_attempt branch and
        # never reaches the checkpoint branch, so a flip inside the artifact
        # half would never run for the one node the record exists for. A
        # non-success end leaves the record pending — that is the evidence a
        # recovery must reconcile rather than blindly repeat.
        #
        # A publisher that WITHHELD the publish returns rc 0 by contract, so
        # its node end is ``success`` while nothing landed — see
        # ``_is_landed_effect_end``.
        if _is_landed_effect_end(status, fr):
            mc.mark_effect_done(run_dir, node_id)
        now = int(time.time())
        attempt_started = _attempt_started.get(node_id, started_at)
        cost_usd, max_call_id = mc.node_llm_cost_usd(
            db, run_id, after_id=_cost_floor)
        failure_class = None
        if status != "success":
            failure_class = mc.failure_class_for_finish_reason(fr)
        if status != "success" or not output_file:
            # No checkpoint to produce (a failure, or a success with nothing
            # on disk to checkpoint) — the ledger row is still mandatory.
            append_rc = mc.append_node_attempt(
                db, run_id, node_id, status=status,
                node_type=node_type or "", started_at=attempt_started,
                ended_at=now, failure_class=failure_class,
                cost_usd=cost_usd, initiator="python", move_kind=move_kind,
            )
            if append_rc == 0:
                _cost_floor = max(_cost_floor, max_call_id)
                _attempt_started[node_id] = now
            return
        # input_hash is per-(run, node) in E1; E2 will fold in upstream
        # input sha256s so a config change invalidates exactly the right
        # subtree.
        input_hash = hashlib.sha256(
            f"{run_id}|{node_id}|{recipe_eff}".encode()).hexdigest()
        # (E4) recover the node's claude session id from the dispatch sidecar
        # so write_checkpoint records it + persists the transcript. Empty for
        # non-claude lanes / when no dispatch happened.
        provider_session_id = ""
        _sc = os.path.join(run_dir, ".sessions", f"{node_id}.session")
        if os.path.isfile(_sc):
            try:
                provider_session_id = open(_sc).read().strip()
            except OSError:
                provider_session_id = ""
        # (E3 liveness) A recover-owned closure can outlive the 15-min lease
        # TTL (the 2026-10-10 session-task-judge recover fenced out its
        # synthesizer checkpoint for exactly that reason). Refresh the lease
        # just before the fenced publish: refresh is token-identity keyed, so
        # a live holder extends cleanly, while a lease stolen by a newer
        # worker no-ops and the fence below rejects — the §7 invariant holds.
        if owner_token:
            try:
                from mini_ork.stores.lease import refresh_lease
                refresh_lease(db, run_id, owner_token)
            except Exception:  # noqa: BLE001 — refresh is best-effort; fence decides
                pass
        ckpt_rc = mc.write_checkpoint(
            db, run_id, node_id,
            status="success", input_hash=input_hash,
            recipe_version=recipe_eff, config_hash=config_hash,
            artifact_paths=[output_file], run_dir=run_dir,
            node_type=node_type or "", started_at=attempt_started,
            ended_at=now, initiator="python",
            owner_token=owner_token, provider_session_id=provider_session_id,
            # RB-29: the ledger row is numbered from the ledger itself
            # (1 + MAX), not from a per-process counter, so a revise-round
            # dispatch continues where the previous round stopped.
            attempt=mc.next_attempt_no(db, run_id, node_id),
            cost_usd=cost_usd, failure_class=None, move_kind=move_kind,
        )
        if ckpt_rc == 0:
            _cost_floor = max(_cost_floor, max_call_id)
            _attempt_started[node_id] = now
            # F4b (per-node git checkpoints, kickoff hr-node-ckpt-refs):
            # capture the post-success worktree into a git ref so a run
            # can roll any node's effect back. The hook is fail-open —
            # a snapshot failure must NEVER fail the node that just
            # succeeded, and a missing import must NEVER break
            # ``import mini_ork.cli.execute`` for every other run.
            # ``run_dir`` is passed (not a pre-resolved target) so the
            # target resolution stays inside the fail-open wrapper and
            # runs only when the ``MO_NODE_GIT_CKPT`` gate is on.
            _node_git_ckpt(run_dir, run_id, node_id)

    return _cp


def _node_git_ckpt(run_dir, run_id, node_id, *, overwrite=True):
    """Fail-open per-node git checkpoint hook (kickoff hr-node-ckpt-refs).

    Called from two places: the per-node ``_cp`` (right after a successful
    ``mc.write_checkpoint``) and ``main()`` once with ``_start`` /
    ``overwrite=False`` (the run's first ref). Either call must NEVER raise
    and NEVER fail the surrounding node/run, so the whole body is wrapped
    in a single ``try/except Exception: pass``. The ``node_checkpoint``
    module is imported lazily — a missing or broken vcs module surfaces
    as a silent skip rather than a hard import error on
    ``import mini_ork.cli.execute``.

    The snapshot target is resolved INSIDE the wrapper, AFTER the
    ``MO_NODE_GIT_CKPT`` gate, using the same ladder as
    ``execute.py:2207`` — the persisted ``run_profile.json`` roots.target
    first, then ``MO_TARGET_CWD``, then ``os.getcwd()``. Keeping the
    resolution here (rather than at the call site) means a bad
    ``MO_SHARED_DRIVE_BACKEND`` propagates as a silent skip instead of
    aborting ``main()`` before ``set_status('executing')`` (the round-1
    HIGH bug: ``resolve_run_roots`` drove ``drive.up()`` outside the
    fail-open wrapper)."""
    if not run_id:
        return
    try:
        gate = context_env("MO_NODE_GIT_CKPT", "1")
        if str(gate).strip() == "0":
            return
        # Resolve the snapshot target from ``run_dir`` via the
        # persisted ``run_profile.json`` ladder (kickoff round 2).
        # ``load_run_roots`` is cheap (a JSON read; no drive side
        # effects), and the persisted ``roots.target`` is what every
        # other resume path relies on — so a run resumed with
        # ``MO_TARGET_CWD`` unset still snaps the worktree the kickoff
        # recorded, not the kickoff's git toplevel.
        target = ""
        roots = load_run_roots(run_dir)
        if roots and getattr(roots, "target", None):
            target = roots.target
        if not target:
            target = context_env("MO_TARGET_CWD") or os.getcwd()
        if not target:
            return
        from mini_ork.vcs import node_checkpoint
        node_checkpoint.snapshot(target, run_id, node_id, overwrite=overwrite)
    except Exception:  # noqa: BLE001 — a checkpoint must never fail a node/run
        pass


_REVIEW_PASS = {"pass", "approve", "approved"}
_REVIEW_REVISE = {"revise", "needs_revision", "request_changes"}
# unknown/other verdicts fall through to verdict_fail (matches bash catch-all)


# ── revise loop (retries edges) ──────────────────────────────────────────────
# A failed node with a `retries` edge sends its findings back to the edge's
# target for a bounded number of rounds, instead of blocking descendants. All
# revise state crosses the process split through the run dir (``revise/``):
# publish_env writes die in pool workers, so the feedback file + current.json
# are the only reliable channel back into the implementer's next dispatch.

def _revise_rounds_limit() -> int:
    """``MO_REVISE_ROUNDS``, default 2. ``<=0`` disables the revise loop."""
    try:
        return int(context_env("MO_REVISE_ROUNDS", "2"))
    except ValueError:
        return 2


def _round_cap(source: str, edge, escalation_edges, revise_rounds_cap: int) -> int:
    """Round cap for one revise edge.

    A recipe that declares a ``recursion:`` block owns its loop: the compiler
    stamps ``recursion.max_iterations`` onto each ``escalates_to`` edge, and
    that declared cap applies unless the operator explicitly sets
    ``MO_REVISE_ROUNDS`` (an empty string counts as unset). Every other edge --
    ``retries`` edges, and all edges of recipes without a recursion block --
    keeps today's ``min(edge.max_rounds, MO_REVISE_ROUNDS)`` rule byte for byte.
    ``revise_rounds_cap <= 0`` still disables the loop for every edge.
    """
    if revise_rounds_cap <= 0:
        return 0
    if source in escalation_edges and not context_env("MO_REVISE_ROUNDS", ""):
        return edge.max_rounds
    return min(edge.max_rounds, revise_rounds_cap)


# ── RB-18: only a real verdict may start a revise round ─────────────────────
# The revise loop used to fire on three things that are not verdicts about the
# code: a node that produced no verdict at all (dispatch error/timeout/config),
# a base that already satisfies the test gate, and an implementer that filed a
# spec-test defect. Each one burned a full implementer round on absent evidence
# (run-1791910825-57872, run-1792136781-59220, run-1792185781-68028).

#: Finish reasons that never carry a verdict about the code. ``timeout``,
#: ``interrupted`` and ``config`` come from the dispatch/config boundary;
#: ``cost_limit`` is a budget abort. None of them judged anything.
_NON_VERDICT_FINISH_REASONS = frozenset(
    {"timeout", "interrupted", "config", "cost_limit"}
)

#: Files an implementer writes when it believes the acceptance test cannot be
#: satisfied by any implementation (RB-18 mechanism 3).
_SPEC_DEFECT_FILENAMES = ("spec-test-defect.md", "questions.md")
_SPEC_DEFECT_REASON_LIMIT = 300


def _revise_skips_non_verdict(field, finish_reason) -> bool:
    """True when ``field`` failed without producing a verdict about the code.

    ``timeout`` / ``interrupted`` / ``config`` / ``cost_limit`` are never
    verdicts for any node type. ``error`` is the reviewer handler's
    dispatch-failure reason (``finish_reason_for_failure``), but a *verifier*
    also reports ``error`` when its check simply failed — that failure IS a
    verdict and must keep driving revise rounds (tests/unit/test_revise_loop.py
    depends on it). Scope ``error`` to the reviewer.
    """
    reason = str(finish_reason or "").strip().lower()
    if reason in _NON_VERDICT_FINISH_REASONS:
        return True
    node_type = field[1] if len(field) > 1 else ""
    return reason == "error" and node_type == "reviewer"


def _is_bytecode_only(paths) -> bool:
    """True when every path is empty or only compiled Python bytecode.

    The kickoff's literal set: ``__pycache__/`` and ``*.py[co]``. An implementer
    whose only "change" is a compiled artifact changed no source, so a base
    that already passes must not be revised (run-1792136293-92791).
    """
    for path in paths or []:
        rel = str(path).replace("\\", "/").strip()
        if not rel:
            continue
        if rel.endswith((".pyc", ".pyo")):
            continue
        if "__pycache__/" in rel or rel == "__pycache__":
            continue
        return False
    return True


def _read_json_object(path):
    """The JSON object at ``path``, or None when absent/unreadable/not a dict."""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _load_verifier_payload(path):
    """Tolerant read of a verifier evidence file.

    Evidence is stdout+stderr merged, so a warning line can precede the JSON
    envelope (audit RB-02: 106/106 evidence files were not strict JSON). Try
    strict first, then the levels parser that scans for the envelope.
    """
    payload = _read_json_object(path)
    if payload is not None:
        return payload
    try:
        return _levels.read_single_verifier_payload(path)
    except Exception:  # noqa: BLE001 — evidence parsing is never fatal here
        return None


def _rc_is_zero(value) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    try:
        return int(str(value).strip()) == 0
    except (TypeError, ValueError):
        return False


def _test_verifier_reports_no_delta(run_dir) -> bool:
    """True when the test gate failed but both base and candidate exited 0.

    Reads the evidence surfaces the verifier handler persists
    (``verifier_<stem>.json``, e.g. ``verifier_test.json``) plus the
    ``test-verdict.json`` mirror some recipes write. Only a *failing* verdict
    (``pass`` explicitly False) qualifies: a green run is never rewritten as
    ``not_needed``. RCs are read from the flat keys (framework-edit /
    spec harness: ``candidate_rc``/``base_rc``), code-fix's ``post_rc``, the
    nested ``replay`` dict, and finally the oracle's reason string.
    """
    if not run_dir or not os.path.isdir(run_dir):
        return False
    names = ["test-verdict.json"]
    try:
        names += sorted(
            name for name in os.listdir(run_dir)
            if name.startswith("verifier_") and name.endswith(".json")
        )
    except OSError:
        pass
    for name in names:
        payload = _load_verifier_payload(os.path.join(run_dir, name))
        if not isinstance(payload, dict) or payload.get("pass") is not False:
            continue
        replay = payload.get("replay")
        if not isinstance(replay, dict):
            replay = {}
        candidate = payload.get("candidate_rc", payload.get("post_rc"))
        if candidate is None:
            candidate = replay.get("candidate_rc")
        base = payload.get("base_rc")
        if base is None:
            base = replay.get("base_rc")
        if candidate is None or base is None:
            try:
                blob = f"{payload.get('reason') or ''} {json.dumps(payload)}"
            except (TypeError, ValueError):
                blob = str(payload.get("reason") or "")
            if "no candidate-pass/base-fail delta" in blob:
                cand_match = re.search(r"candidate rc=(-?\d+)", blob)
                base_match = re.search(r"base rc=(-?\d+)", blob)
                if cand_match and base_match:
                    candidate = cand_match.group(1)
                    base = base_match.group(1)
        if _rc_is_zero(candidate) and _rc_is_zero(base):
            return True
    return False


def _implementer_diff_is_empty_or_bytecode(run_dir) -> bool:
    """True when the implementer's recorded delta is empty or bytecode-only.

    A missing or unreadable summary means *unknown*, never "no change": closing
    a run as already-satisfied on evidence we could not read would hide real
    work.
    """
    if not run_dir:
        return False
    payload = _read_json_object(os.path.join(run_dir, "implementer-summary.json"))
    if payload is None or not isinstance(payload.get("files_changed"), list):
        return False
    return _is_bytecode_only(payload["files_changed"])


def _already_satisfied_at_base(run_dir) -> bool:
    """RB-18: the test gate's no-delta failure plus a no-op implementer.

    No code round can improve a base that already passes when the implementer
    changed nothing, so the run is terminal ``not_needed`` rather than revised.
    """
    return (
        _test_verifier_reports_no_delta(run_dir)
        and _implementer_diff_is_empty_or_bytecode(run_dir)
    )


def _spec_defect_report(run_dir):
    """``(filename, first 300 chars)`` of an implementer-filed defect, or None."""
    if not run_dir:
        return None
    for name in _SPEC_DEFECT_FILENAMES:
        path = os.path.join(run_dir, name)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                return name, handle.read()[:_SPEC_DEFECT_REASON_LIMIT]
        except OSError:
            continue
    return None


def _verifier_stem(field) -> str:
    """The verifier evidence stem for a node field (mirrors ``_handle_verifier``).

    ``verifier_<stem>.json`` is the run-local evidence the reviewer input
    assembly reads; the stem derives from the node's verifier_ref (field[5]),
    falling back to the node id when no verifier script is declared.
    """
    verifier_ref = (field[5] if len(field) > 5 else "") or ""
    if verifier_ref.startswith("verifiers/"):
        stem = verifier_ref[len("verifiers/"):]
    else:
        stem = verifier_ref or field[0]
    if stem.endswith((".sh", ".py")):
        stem = stem[:-3]
    return stem


def _condition_artifact_text(run_dir: str, field) -> str | None:
    """Read the artifact body the condition predicate should evaluate against.

    For a verifier node this is the same ``verifier_<stem>.json`` the
    publisher consumes (per F4 of p1-1-condition-edges: "the same
    evidence-json machinery ``_verifier_stem`` uses"). For other node types
    we return ``None`` for now — extending the surface is a separate
    feature; the spec asks the operator to author conditions against the
    verifier evidence path, which is the only artifact every gate-shaped
    node produces.

    Returns the file body as a string (NOT a parsed dict) so the predicate
    can distinguish a parse failure from a schema mismatch when it runs
    ``evaluate_condition``. ``None`` means "no artifact at this path";
    the predicate treats that as a missing artifact (F2: warn, do not fire).
    """
    node_type = field[1] if len(field) > 1 else ""
    if node_type == "verifier":
        stem = _verifier_stem(field)
        evidence = os.path.join(run_dir, f"verifier_{stem}.json")
        if os.path.isfile(evidence):
            try:
                with open(evidence, encoding="utf-8") as fh:
                    return fh.read()
            except OSError:
                return None
    return None


def _check_condition_feedback_nonempty(
    run_dir: str, field, feedback_path: str
) -> None:
    """C4 of p1-1-condition-edges: a condition-fired round with empty
    feedback is forbidden (issue-#13 bug class).

    An implementer re-running with no findings will guess and waste the
    round. The condition-fired path already prefers the standard reason
    keys (``error_summary``, ``reasons``, ``failed_checks``, ``verdict``)
    and falls back to a compact JSON dump of the artifact; the only way
    feedback can be empty is if every standard key was empty AND the
    artifact itself is empty / no artifact was written. Surface that
    as a hard error so the operator can fix the verifier rather than
    re-running blind.
    """
    node_id = field[0]
    node_type = field[1] if len(field) > 1 else ""
    if node_type != "verifier":
        return
    stem = _verifier_stem(field)
    evidence = os.path.join(run_dir, f"verifier_{stem}.json")
    body = ""
    if os.path.isfile(evidence):
        try:
            with open(evidence, encoding="utf-8", errors="replace") as fh:
                body = fh.read()
        except OSError:
            body = ""
    if not body:
        raise RuntimeError(
            f"condition-fired round for {node_id} produced empty feedback "
            f"(C4): verifier_{stem}.json is missing or empty; the predicate "
            f"fired but the implementer would re-run blind. Fix the verifier "
            f"to populate reasons/error_summary/failed_checks/verdict, or "
            f"drop the condition: clause from the edge."
        )
    # The compact-JSON-dump fallback in ``_revise_failure_section`` is the
    # last line of defence: the artifact text is present but no standard
    # key was populated. C4 forbids the round firing with truly empty
    # feedback; the compact dump ensures the section is at least the
    # artifact body. This check is satisfied as long as the artifact
    # body is non-empty.
    if os.path.isfile(feedback_path):
        try:
            with open(feedback_path, encoding="utf-8", errors="replace") as fh:
                content = fh.read()
        except OSError:
            content = ""
        if node_id and content and f"## {node_id} (verifier)" not in content:
            # The condition-fired source did not land a section. The writer
            # in ``_write_revise_feedback`` always emits one per source, so
            # the only way to land here is a logic error upstream.
            raise RuntimeError(
                f"condition-fired round for {node_id} missing a section in "
                f"{feedback_path} (C4)"
            )


def _tail_lines(path: str, count: int) -> list[str]:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.readlines()[-count:]
    except OSError:
        return []


# A line that reads like a real failure: a compiler diagnostic (rustc/tsc
# ``error[E0xxx]``, ``--> file:line``), a test-runner verdict (``FAILED``), or a
# Python traceback / assertion. Used to pull the SUBSTANCE out of a verifier log
# for a revise round — the JSON verdict line alone ("post-patch failing; see
# log") leaves the implementer fixing blind (issue #13).
_ERROR_LINE_RE = re.compile(
    r"^\s*(?:error|assert|traceback)\b|-->|\bFAILED\b|\w*Error\b", re.IGNORECASE)


def _error_lines(path: str, max_lines: int = 40, max_bytes: int = 6000) -> list[str]:
    """Error-bearing lines from a verifier log, capped so the round keeps issue
    #9b's budget — findings, not the whole attempt."""
    out: list[str] = []
    used = 0
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not _ERROR_LINE_RE.search(line):
                    continue
                stripped = line.rstrip("\n")
                used += len(stripped) + 1
                if used > max_bytes:
                    break
                out.append(stripped)
                if len(out) >= max_lines:
                    break
    except OSError:
        return []
    return out


def _verifier_log_candidates(run_dir: str, stem: str) -> list[str]:
    """Existing verifier-log paths for *stem*, in preference order.

    Three naming conventions coexist in run dirs: ``verifier_<stem>.log`` (the
    code-fix verifiers, ``recipes/code-fix/verifiers/test.py``), the older
    ``verifier-<stem>.log`` (hyphen, some workflow runs), and
    ``evidence/<stem>.log`` written by verifier-ref nodes. A newest-first
    ``evidence/<stem>-*.log`` glob follows for per-run evidence copies. Only
    paths that exist are returned."""
    out = [os.path.join(run_dir, f"verifier_{stem}.log"),
           os.path.join(run_dir, f"verifier-{stem}.log"),
           os.path.join(run_dir, f"evidence/{stem}.log")]
    ev_dir = os.path.join(run_dir, "evidence")
    if os.path.isdir(ev_dir):
        out.extend(sorted(glob.glob(os.path.join(ev_dir, f"{stem}-*.log")),
                          key=os.path.getmtime, reverse=True))
    return [p for p in out if os.path.isfile(p)]


def _reviewer_evidence_candidates(run_dir: str, node_id: str) -> list[str]:
    """Existing reviewer-evidence paths, in preference order.

    A reviewer's file depends on its node class: the classic reviewer writes
    ``review-<id>.json``; a panel gate (recursive-validate-impl/tier4_synth)
    writes ``panel-verdict.json`` — which rubric-prescreen may later overwrite
    with its scoring shape, the agent's own object surviving only in
    ``panel-verdict.json.stdout.md`` (write_preserving_agent's capture). The
    engine-written ``review-verdict.json`` envelope (verdict + merged reasons)
    is the most stable of the four. Only paths that exist are returned."""
    out = [os.path.join(run_dir, f"review-{node_id}.json"),
           os.path.join(run_dir, "review-verdict.json"),
           os.path.join(run_dir, "panel-verdict.json.stdout.md"),
           os.path.join(run_dir, "panel-verdict.json")]
    return [p for p in out if os.path.isfile(p)]


def _load_review_json(path: str):
    """(dict-or-None, raw-body) for a reviewer evidence file.

    Tolerates the agent echo's ```json fences and surrounding prose (the
    ``.stdout.md`` capture holds both): plain ``json.loads`` first, then the
    first brace-balanced object via ``raw_decode`` scans. Mirrors
    ``_parse_verifier_json``'s banner tolerance for the reviewer side."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            body = fh.read()
    except OSError:
        return None, ""
    try:
        obj = json.loads(body)
        if isinstance(obj, dict):
            return obj, body
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    start = body.find("{")
    while start != -1:
        try:
            obj, _end = decoder.raw_decode(body, start)
            if isinstance(obj, dict):
                return obj, body
        except ValueError:
            pass
        start = body.find("{", start + 1)
    return None, body


def _revise_failure_section(run_dir: str, field, finish_reason: str) -> str:
    """One per-source section of a revise feedback file."""
    node_id, node_type = field[0], field[1]
    lines = [f"## {node_id} ({node_type})"]
    if node_type == "verifier":
        stem = _verifier_stem(field)
        evidence = os.path.join(run_dir, f"verifier_{stem}.json")
        lines.append(f"verifier evidence: verifier_{stem}.json")
        body = ""
        if os.path.isfile(evidence):
            try:
                with open(evidence, encoding="utf-8", errors="replace") as fh:
                    body = fh.read()
            except OSError:
                body = ""
        summary = ""
        data = None
        failed_check_names: list[str] | None = None
        if body:
            try:
                data = json.loads(body)
            except Exception:
                data = None
            if isinstance(data, dict):
                # A name list is the check ids the verifier itself deemed
                # failing; a non-string entry (some artifacts put dicts here)
                # is no filter at all, not a filter nothing can match.
                raw_names = data.get("failed_checks")
                if (isinstance(raw_names, list) and raw_names
                        and all(isinstance(name, str) for name in raw_names)):
                    failed_check_names = raw_names
                for key in ("error_summary", "reasons", "failed_checks", "verdict"):
                    value = data.get(key)
                    if value:
                        summary = json.dumps(value)[:4000]
                        break
                evidence_path = data.get("evidence_path")
                if evidence_path:
                    lines.append(f"evidence_path: {evidence_path}")
            else:
                summary = body[:4000]
        if summary:
            lines.append(f"error summary: {summary}")
        else:
            # C4 of p1-1-condition-edges: a condition-fired round with empty
            # feedback is forbidden. When the standard reason keys are all
            # empty AND the round was condition-fired, fall back to a compact
            # JSON dump of the artifact (capped at 4000 chars) so the
            # implementer has SOMETHING to work with — the predicate said
            # "fire" and the implementer needs to know why. The rc path keeps
            # the historical "(no verifier evidence produced)" message; an
            # rc-failed verifier with no reasons is the operator's
            # responsibility, not a bug in this feature.
            if finish_reason == CONDITION_FIRED_FINISH_REASON and body:
                lines.append(
                    "condition fired: artifact contains no reason keys "
                    "(error_summary / reasons / failed_checks / verdict); "
                    "falling back to compact artifact dump:"
                )
                try:
                    compact_obj = json.loads(body)
                    compact = json.dumps(compact_obj, separators=(",", ":"))
                except Exception:
                    compact = body
                lines.append(compact[:4000])
            else:
                lines.append("(no verifier evidence produced)")
        # The verifier's OWN error lines — the substance a reviewer/implementer
        # needs. A round file carrying only the JSON verdict ("post-patch
        # failing; see log") makes the next attempt fix blind (issue #13), so
        # pull the real diagnostics from whichever log convention this run used.
        #
        # A sectioned static-check log leads with the FAILED checks: the
        # log's error-shaped lines include a passing check's by-design failures
        # (the forward apply-check), which sent three repair rounds to fix a
        # check that had passed. Verdict-first selection beats text heuristics.
        candidates = _verifier_log_candidates(run_dir, stem)
        failing_lines: list[str] = []
        failing_log = ""
        for candidate in candidates:
            failing_lines = failing_sections(candidate, failed_check_names)
            if failing_lines:
                failing_log = candidate
                break
        if failing_lines:
            lines.append(f"failing checks ({os.path.basename(failing_log)}):")
            lines.extend(failing_lines)
        else:
            for candidate in candidates:
                errors = _error_lines(candidate)
                if errors:
                    lines.append(f"verifier errors ({os.path.basename(candidate)}):")
                    lines.extend(errors)
                    break
            else:
                # No error-looking line: fall back to a bounded tail so a
                # non-error diagnostic (e.g. a summary block) is still visible.
                for candidate in candidates:
                    tail = _tail_lines(candidate, 40)
                    if tail:
                        lines.append(f"evidence tail ({os.path.basename(candidate)}):")
                        lines.extend(line.rstrip("\n") for line in tail)
                        break
    elif node_type == "reviewer":
        # A reviewer's evidence file depends on its node class (see
        # _reviewer_evidence_candidates); the first candidate that parses to a
        # dict wins. A missing classic review-<id>.json used to leave the
        # section empty, so a failed panel-gate run revised blind
        # (run-1791760519-72158 D1: feedback was only "the change needs a
        # revision" while panel-verdict.json held per-lens blockers).
        data, body, source_name = None, "", ""
        for candidate in _reviewer_evidence_candidates(run_dir, node_id):
            data, body = _load_review_json(candidate)
            if data is not None:
                source_name = os.path.basename(candidate)
                break
        if source_name:
            lines.append(f"review evidence: {source_name}")
        if isinstance(data, dict):
            lines.append(f"verdict: {data.get('verdict', 'unknown')}")
            notes = data.get("notes")
            if notes:
                if isinstance(notes, list):
                    lines.append("notes:")
                    lines.extend(f"- {note}" for note in notes)
                else:
                    lines.append(f"notes: {notes}")
            elif data.get("reasons"):
                lines.append(f"reasons: {json.dumps(data['reasons'])[:4000]}")
            # Structured findings are the actionable unit the implementer
            # needs: a bare verdict with prose notes makes the next attempt
            # fix blind. Ids let the reviewer's ledger state "was F1 fixed?".
            listed_ids: set[str] = set()
            findings = data.get("findings")
            if isinstance(findings, list) and findings:
                lines.append("findings:")
                for finding in findings:
                    if not isinstance(finding, dict):
                        continue
                    finding_id = finding.get("id")
                    text = (f"- [{finding_id or '?'}] "
                            f"{finding.get('severity') or 'medium'} "
                            f"{finding.get('file', '')}:{finding.get('line', 0)} — "
                            f"{finding.get('issue', '')}")
                    instances = finding.get("instances")
                    if isinstance(instances, list) and instances:
                        spots = [f"{item.get('file', '')}:{item.get('line', 0)}"
                                 for item in instances if isinstance(item, dict)]
                        if spots:
                            text += f" (also at {', '.join(spots)})"
                    lines.append(text)
                    if finding_id:
                        listed_ids.add(str(finding_id))
            # Findings that stayed open from earlier reviews but this review
            # did not repeat still bind the next attempt (kickoff rev6-r5a).
            extra = []
            for ledger_line in review_ledger.feedback_lines(
                    run_dir, review_ledger.attempt_no(run_dir)):
                match = re.match(r"- \[([^\]]+)\]", ledger_line)
                if match and match.group(1) in listed_ids:
                    continue
                extra.append(ledger_line)
            if extra:
                lines.append("still open from earlier reviews:")
                lines.extend(extra)
            # Panel-gate probes: the actionable unit is the FAILED probe, and
            # a passing majority hides it in a long list — surface only the
            # probes whose panel_consensus is not a pass, bounded.
            probes = data.get("dod_probe_results")
            if isinstance(probes, list):
                for probe in probes:
                    if isinstance(probe, dict) and probe.get("panel_consensus") != "pass":
                        lines.append(f"failed probe {probe.get('id', '?')}: "
                                     f"{json.dumps(probe)[:1500]}")
        elif body:
            lines.append(f"(review file unparseable): {body[:4000]}")
        else:
            lines.append("(no reviewer evidence produced)")
    else:
        lines.append(f"finish reason: {finish_reason or 'failed'}")
    return "\n".join(lines)


def _write_revise_feedback(run_dir: str, round_no: int, max_rounds: int,
                           sources, scope: str = "",
                           fresh_tree: bool = False) -> str:
    """Write ``<run_dir>/revise/[<scope>/]round-<n>.md`` and return its path."""
    revise_dir = os.path.join(run_dir, "revise", scope)
    os.makedirs(revise_dir, exist_ok=True)
    header = (f"Round {round_no} of {max_rounds}: the previous attempt was checked and "
              "these problems were found. ")
    if fresh_tree:
        header += (
            "Its edits have been removed: the working tree is back to how it was before "
            "that attempt. Do the whole task again and choose the approach yourself. The "
            "result must not have these problems; where they name files or lines, they "
            "mean the removed edits.\n")
    else:
        header += (
            "Fix ONLY these problems, on top of the changes already "
            "in the working tree. Do not start over, and do not revert your earlier work.\n")
    if round_no == max_rounds:
        header += (
            "This is the last revision round. If a finding survived an earlier "
            "fix, do not patch the same lines again: choose a different approach "
            "for it.\n"
        )
    sections = [_revise_failure_section(run_dir, field, finish_reason)
                for field, _rc, finish_reason in sources]
    path = os.path.join(revise_dir, f"round-{round_no}.md")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(header + "\n\n".join(sections) + "\n")
    return path


def _write_revise_current(run_dir: str, round_no: int, max_rounds: int,
                          feedback_path: str, target: str = "",
                          private: bool = False,
                          fresh_tree: bool = False) -> None:
    """Name the round in flight. ``private`` hides it from every node but
    ``target`` (``execute_handlers._read_revise_feedback``). ``fresh_tree``
    says the previous attempt's edits are gone from the working tree."""
    revise_dir = os.path.join(run_dir, "revise")
    os.makedirs(revise_dir, exist_ok=True)
    with open(os.path.join(revise_dir, "current.json"), "w", encoding="utf-8") as fh:
        json.dump({"round": round_no, "max_rounds": max_rounds,
                   "feedback": feedback_path, "target": target,
                   "private": private, "fresh_tree": fresh_tree}, fh)


def _node_revise_artifacts(run_dir: str, field) -> list[str]:
    """Per-node output files that must leave the run root on a revise round."""
    node_id, node_type = field[0], field[1]
    if node_type == "verifier":
        return [os.path.join(run_dir, f"verifier_{_verifier_stem(field)}.json")]
    if node_type == "reviewer":
        # Same convention set as _reviewer_evidence_candidates: a panel-gate
        # reviewer leaves panel-verdict.json (+ the .stdout.md capture) and
        # the engine-written review-verdict.json envelope. Archiving them
        # keeps the next round's section reading FRESH evidence, not the
        # round that just failed. Missing files are skipped by the caller.
        return [os.path.join(run_dir, f"review-{node_id}.json"),
                os.path.join(run_dir, "review-verdict.json"),
                os.path.join(run_dir, "panel-verdict.json.stdout.md"),
                os.path.join(run_dir, "panel-verdict.json")]
    if node_type == "implementer":
        return [os.path.join(run_dir, f"impl-{node_id}.log")]
    return []


def _archive_revise_round(run_dir: str, round_no: int, reset_fields,
                          scope: str = "") -> None:
    """Move the prior round's outputs out of the run root into
    ``revise/[<scope>/]round-<n>/``.

    History is kept so the next round's reviewer never reads stale files; the
    reset nodes re-run and write fresh evidence.
    """
    dest = os.path.join(run_dir, "revise", scope, f"round-{round_no}")
    os.makedirs(dest, exist_ok=True)
    if scope:
        # The target's captured reply. A stale copy beside the next one would
        # still be read as its manifest (`Spec tests written:`).
        for name in (f"context-{scope}.json", f"context-{scope}.json.stdout.md"):
            if os.path.isfile(os.path.join(run_dir, name)):
                shutil.move(os.path.join(run_dir, name), os.path.join(dest, name))
    for field in reset_fields:
        for source in _node_revise_artifacts(run_dir, field):
            if os.path.isfile(source):
                try:
                    shutil.move(source, os.path.join(dest, os.path.basename(source)))
                except OSError:
                    pass
    # The round's diff, snapshot and computed delta travel together so the
    # next review can diff its tree against the one archived here.
    for name in ("review-diff.patch", "review-tree.txt", "review-delta.patch"):
        source = os.path.join(run_dir, name)
        if os.path.isfile(source):
            try:
                shutil.move(source, os.path.join(dest, name))
            except OSError:
                pass


# Roles ``steer_run`` accepts (web/control._STEER_ROLES). A node type outside
# this set steers the run-wide queue via ``any`` instead of being rejected.
_ORCH_STEER_ROLES = {"planner", "implementer", "reviewer", "verifier"}


def _open_state_db(db_path):
    """Open a StateDB over the run's state.db path, or None if unusable.

    The per-run orchestrator's HELP branch calls ``web.control.steer_run``, which
    wants a ``StateDB`` instance (not the path string the loop carries). Reuse
    the exact reader the web routes construct — do not open a second connection
    style.
    """
    if not db_path or not os.path.isfile(db_path):
        return None
    try:
        from mini_ork.web.db import StateDB

        return StateDB(db_path)
    except Exception:
        return None


def _emit_orchestrator_armed(db, run_id: str) -> None:
    """Write one ``orchestrator.armed`` receipt for this run.

    Called exactly once, where the engine commits to the dependency-graph path
    with the layer enabled. The run page reads the receipt back to tell two
    states apart that ``runner_orchestrator.enabled()`` conflates:

      * **armed and quiet** — the layer is on *this* path and simply had
        nothing to do, because every node stayed green; and
      * **enabled but never wired** — the layer is on globally, but this run
        executed on a path that never calls it, so it structurally could not
        act.

    Only the first may read as "armed". Fail-safe: a missing table or an
    unwritable DB costs the receipt, never the run.
    """
    try:
        from mini_ork.observability.node_events import mo_run_emit

        mo_run_emit(run_id, "orchestrator.armed",
                    json.dumps({"reason": "wired on the dependency-graph path"}),
                    db=db)
    except Exception as exc:  # noqa: BLE001 — the receipt is best-effort
        print(f"execute: orchestrator armed receipt skipped: {exc}", file=sys.stderr)


def _orchestrator_act(run_dir, db, run_id, outcomes, retry_edges, *, revision_state):
    """Realize one per-run-orchestrator action per failed node in this wave.

    Called (unless ``MO_RUN_ORCHESTRATOR`` explicitly disables the layer) once per dependency-graph
    wave with that wave's ``outcomes`` — ``(field, rc, finish_reason)`` tuples.
    For each failed node it asks the pure decision core (``on_node_boundary``)
    for one Action and performs the side effect, reusing existing machinery:

      * HELP  — ``steer_run`` with the guard-checked message; a message that
                would mutate the node's contract is rejected and an
                ``orchestrator.help.rejected`` row is emitted instead.
      * REPAIR— the bounded brief via the existing ``_write_revise_feedback``.
      * MUTATE— ``orchestrator.mutate.proposed``; the declared retries edge owns
                the re-run (we reuse ``_control_descendants`` to scope it rather
                than re-queue here, which would double-count ``fail_count``).
      * PROMOTE— ``orchestrator.promote.filed``; never ``apply_mutation`` (that
                stays the post-run, held-out-gated path).

    Never invents retries edges. The one global budget gate
    (``MO_ORCH_BUDGET_USD``) is fed the run's real spend from the cost ledger,
    so exceeding the cap silences the orchestrator for the rest of the wave.
    Whole body is fail-safe: any exception prints one line to stderr and returns
    — the orchestrator can never take a run down.
    """
    try:
        from mini_ork.orchestration.runner_orchestrator import (
            HELP,
            MUTATE,
            PROMOTE,
            REPAIR,
            guard_steer,
            on_node_boundary,
            steer_message,
        )
        from mini_ork.observability.node_events import mo_node_emit

        round_used = revision_state.get("round_used") or {}
        control_descendants = revision_state.get("_control_descendants")

        # The global budget gate reads the run's REAL spend. Passing nothing
        # would leave ``spent_usd`` at its 0.0 default and the documented
        # ``MO_ORCH_BUDGET_USD`` cap could never close. ``run_cost`` returns
        # None when the ledger is unreadable; that degrades to 0.0 (gate open),
        # never to a spurious block.
        try:
            from mini_ork.cost_ledger import run_cost as _run_cost

            _spent = _run_cost(db, run_id)
        except Exception:
            _spent = None
        spent_usd = float(_spent) if _spent is not None else 0.0

        for field, rc, finish_reason in outcomes:
            if rc == 0 or rc == REVIEW_PAUSE_RC:
                # A paused node is awaiting a human decision, not a failed
                # one — the per-run orchestrator's ``on_node_boundary`` decision
                # core treats ``rc != 0`` as a failure, which would steer/run
                # repair/launch a mutate on a parked run. Skip it: the gate's
                # ``park`` already settled the next move.
                continue
            node_id, node_type = field[0], field[1]
            action = on_node_boundary({
                "run_id": run_id,
                "node_id": node_id,
                "node_type": node_type,
                "rc": rc,
                "finish_reason": finish_reason,
                "has_retries_edge": node_id in retry_edges,
                "db": db,
            }, spent_usd=spent_usd)
            if action is None:
                continue

            if action.kind == HELP:
                message = steer_message(action)
                if not guard_steer(message):
                    mo_node_emit(run_id, node_id, node_type,
                                 "orchestrator.help.rejected",
                                 json.dumps({"reason": action.reason}), db=db)
                    continue
                steer_db = _open_state_db(db)
                if steer_db is not None:
                    steer_run = _import_steer_run()
                    if steer_run is not None:
                        steer_run(
                            steer_db, run_id, message,
                            role_target=(node_type if node_type in _ORCH_STEER_ROLES
                                         else "any"),
                            severity="info",
                        )
            elif action.kind == REPAIR:
                edge = retry_edges.get(node_id)
                if edge:
                    target_id, max_rounds = edge
                    round_no = int(round_used.get(target_id, 0)) + 1
                    _write_revise_feedback(
                        run_dir, round_no, max_rounds, [(field, rc, finish_reason)])
            elif action.kind == MUTATE:
                proposal = dict(action.payload)
                if node_id in retry_edges and callable(control_descendants):
                    # The declared edge re-runs this node and its descendants
                    # through the revise loop below — the single owner of the
                    # fail-count bookkeeping a re-queue requires. Surface the
                    # exact node set rather than re-queueing from here.
                    proposal["reset_descendants"] = sorted(control_descendants(node_id))
                # SDE-5a: persist the proposed mutation as a typed graph patch
                # (applied later through `recover --workflow`). Best-effort and
                # locally guarded: the outer handler is wave-scoped, so a raise
                # here would silently cost every later node its action.
                try:
                    from mini_ork.recovery import graph_patch

                    patch_kind = ("rerun"
                                  if proposal.get("effective_locus") == "verifier"
                                  else "replan")
                    patch_number = graph_patch.propose(run_dir, {
                        "kind": patch_kind,
                        "from_node": node_id,
                        "reason": action.reason,
                        "source": "orchestrator",
                    })
                    if patch_number is not None:
                        proposal["graph_patch"] = patch_number
                except Exception as exc:  # noqa: BLE001 — proposal never blocks the run
                    print(f"[orchestrator] graph patch propose skipped: {exc}",
                          file=sys.stderr)
                mo_node_emit(run_id, node_id, node_type,
                             "orchestrator.mutate.proposed",
                             json.dumps(proposal), db=db)
            elif action.kind == PROMOTE:
                mo_node_emit(run_id, node_id, node_type,
                             "orchestrator.promote.filed",
                             json.dumps(action.payload), db=db)
    except Exception as exc:  # noqa: BLE001 — never take a run down
        print(f"[orchestrator] skipping wave: {exc}", file=sys.stderr)
        return


def _import_steer_run():
    """Lazily resolve ``web.control.steer_run`` (kept out of module import so a
    web-layer import cycle can never reach the default execute path)."""
    try:
        from mini_ork.web.control import steer_run

        return steer_run
    except Exception:
        return None


from mini_ork.cli.execute_handlers import (  # noqa: E402,F401
    EARLY_NODE_HANDLERS,
    NODE_HANDLER_REGISTRY,
    NodeDispatch,
    _IMPLEMENTER_SUBMODES,
    _classify_review_node,
    _eval_artifact_text,
    _handle_eval,
    _handle_implementer,
    _handle_planner_early,
    _handle_publisher,
    _handle_reflector_early,
    _handle_researcher,
    _handle_reviewer,
    _handle_rollback,
    _handle_transform,
    _handle_verifier,
    _read_run_trajectory,
    _revert_working_tree,
    _rollback_strategy,
    _stamp_run_eval_reward,
    _verifier_noise_rates,
    _warn_if_jury_not_decorrelated,
    dispatch_node,
    register_implementer_submode,
    register_node_handler,
    REVIEWER_VERDICT_UNPARSEABLE,
    REVIEWER_ESCALATED,
)


if __name__ == "__main__":
    raise SystemExit(main())
