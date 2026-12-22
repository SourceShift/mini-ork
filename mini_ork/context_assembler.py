"""Canonical bounded ContextPack builder and prompt-context helpers.

Owns context_assemble (the ContextPack JSON builder with the rlm-6
slice-provider seam), failure_modes_md (the "Learned failure modes" prompt
block, incl. the 2026-06-13 project-scope filter), prior_runs_md (per-RUN
outcome memory block). The ContextNest capsule/retrieve wrappers and the
operator-steering and active-state blocks delegate to their native owners.

This module is the context-engine seam: what it emits is exactly what gets
injected into planner/worker prompts, so an evolvable-playbook loop (GEPA-style
weight-free improvement) plugs in here by scoring which emitted lessons help.

Only verified learnings reach prompts (user rule 2026-10-07): approved+lessoned
patterns, verified theme lessons, and operator preferences. Raw gradients are
evidence for verification, not guidance — they are injected only when
``MO_INJECT_UNVERIFIED=1``, which is off by default.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import sqlite3
import sys
import time

from mini_ork.context import context_env
from mini_ork.learning import themes
from mini_ork.similarity import rank_raw

FRAMEWORK_INTERNAL_PREFIXES = (
    "workflow.", "verifier.", "gate.", "recipe.",
    "provenance.", "provider.", "cache.", "dispatcher.",
)

# similar_lessons relevance floor. The old 0.15 admitted weak 0.16–0.35 cosine
# matches (off-topic telemetry noise) into every pack; a block that is mostly
# noise trains the reader to skip it. 0.35 keeps only on-topic lessons;
# ``MO_SIMILAR_LESSONS_FLOOR`` overrides for experiments.
_SIMILAR_LESSONS_FLOOR_DEFAULT = 0.35

def _log_context_failure(source: str, exc: Exception) -> None:
    """Record that an optional context source could not be read.

    Every source in this module is best-effort: a missing lessons table or an
    unreadable preferences file must not fail prompt assembly, so the handler
    still continues with an empty block. But the failure is *stated* — with
    ``MO_CONTEXT_DEBUG=1`` it names the block that went missing, which is the
    difference between a designed fallback and an invisible one. Verified by
    ``mini-ork fallbacks``: a bare ``except Exception: pass`` here would mean
    the layer that injects the "no silent fallback" rule breaks it itself.
    """
    if os.environ.get("MO_CONTEXT_DEBUG") == "1":
        sys.stderr.write(
            f"[context] {source} unavailable: {type(exc).__name__}: {exc}\n")


def _similar_lessons_floor() -> float:
    """Resolved similar_lessons score floor (env-overridable, fail-safe)."""
    try:
        return float(os.environ.get("MO_SIMILAR_LESSONS_FLOOR", _SIMILAR_LESSONS_FLOOR_DEFAULT))
    except (TypeError, ValueError):
        return _SIMILAR_LESSONS_FLOOR_DEFAULT


def _db_path(db: str | None) -> str:
    """Resolve the state DB: explicit arg → ``MINI_ORK_DB`` → ``$MINI_ORK_HOME/state.db``.

    Never raises: an unset ``MINI_ORK_DB`` falls back to the home default
    (home default ``.mini-ork``), matching ``RunContext.db_or_default`` and the
    documented contract. Reading through ``context_env`` (not bare
    ``os.environ``) keeps the per-run contextvar isolation layer authoritative.
    Callers already fail soft on a missing file (``if not os.path.isfile(dbp):
    return ""``), so an absent default resolves to no block rather than an error.
    """
    if db:
        return db
    env = context_env("MINI_ORK_DB")
    if env:
        return env
    return os.path.join(context_env("MINI_ORK_HOME") or ".mini-ork", "state.db")


def approx_tokens(s: str) -> int:
    """Rough estimate: 1 token ~ 4 chars (parity with bash)."""
    return max(1, len(s) // 4)


# ── slice providers (rlm-6 seam) ─────────────────────────────────────────────

def slice_provider_default(pack: dict, budget: int) -> dict:
    """Legacy 64K-truncate: trim prior_runs then failure_modes, tag summary."""
    tokens_used = approx_tokens(json.dumps(pack))
    if tokens_used > budget:
        while tokens_used > budget and pack["prior_similar_runs"]:
            pack["prior_similar_runs"].pop()
            pack["_truncated"] = True
            tokens_used = approx_tokens(json.dumps(pack))
        while tokens_used > budget and pack["known_failure_modes"]:
            pack["known_failure_modes"].pop()
            pack["_truncated"] = True
            tokens_used = approx_tokens(json.dumps(pack))
        pack["_truncation_summary"] = (
            f"Context truncated to fit {budget} token budget; "
            f"oldest prior_runs and low-confidence failure_modes removed.")
    return pack


def slice_provider_paged(pack: dict, budget: int) -> dict:
    pack = slice_provider_default(pack, budget)
    pack["_slice_provider"] = "paged"
    pack["_next_slice_hint"] = (
        "Fetch additional slices via context_assemble with the same "
        "MINI_ORK_SLICE_PROVIDER=paged and a follow-on cursor; this "
        "stub only emits the first slice.")
    return pack


SLICE_PROVIDERS = {"default": slice_provider_default, "paged": slice_provider_paged}


# ── per-call prompt-block cap (F6a) ───────────────────────────────────────────

DEFAULT_SECTION_MAX_CHARS = 80_000


def section_max_chars() -> int:
    """MO_CTX_SECTION_MAX_CHARS, default 80K chars (~20K tokens) per inlined
    section. <=0 disables capping."""
    try:
        return int(os.environ.get("MO_CTX_SECTION_MAX_CHARS",
                                  str(DEFAULT_SECTION_MAX_CHARS)))
    except ValueError:
        return DEFAULT_SECTION_MAX_CHARS


def cap_block(text: str, max_chars: int | None = None, *, label: str = "") -> str:
    """F6a: bound one prompt-inlined section. Live-DB receipts (audit F6a):
    reviewer/panel prompts inlined whole verifier JSONs, ledgers and diffs —
    multi-MB sections rode every agentic round-trip (worst measured lens call:
    14.77M input tokens, $2.89, 27 sibling calls with zero output). Keeps the
    head (setup/manifest) and tail (verdict/result) around an omission marker
    so both ends of a section stay reviewable."""
    if max_chars is None:
        max_chars = section_max_chars()
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    head = int(max_chars * 0.6)
    tail = max_chars - head
    omitted = len(text) - head - tail
    name = f" of {label!r}" if label else ""
    return (f"{text[:head]}\n"
            f"…[context cap: omitted {omitted} chars{name}; "
            f"read the full file at the path above if needed]\n"
            f"{text[len(text) - tail:]}")


# ── the ContextPack builder ──────────────────────────────────────────────────

def context_assemble(task_brief_path: str, workflow_node: str,
                     db: str | None = None,
                     verifier_contract: dict | None = None) -> dict:
    """Build the canonical bounded ContextPack."""
    with open(task_brief_path, encoding="utf-8") as fh:
        brief_raw = fh.read()
    budget = int(os.environ.get("MINI_ORK_CTX_BUDGET_TOKENS", "64000"))
    try:
        brief = json.loads(brief_raw)
    except (ValueError, TypeError):
        brief = {"raw": brief_raw}
    task_class = brief.get("task_class", "") if isinstance(brief, dict) else ""
    verifier_contract = verifier_contract or {}

    # An absent DB (uninitialized home) must not be created as a side effect:
    # plain sqlite3.connect() would leave a 0-byte state.db behind now that
    # _db_path() falls back instead of raising. Every query below already fails
    # soft on a missing table, so fall back to a throwaway in-memory handle —
    # the same missing-file tolerance the graph_context block below states
    # explicitly with ``os.path.isfile(gc_db)``.
    dbp = _db_path(db)
    con = sqlite3.connect(dbp if os.path.isfile(dbp) else ":memory:")
    con.row_factory = sqlite3.Row
    cur_run = context_env("MINI_ORK_RUN_ID", "")

    prior_runs = []
    try:
        # Run-level, not trace-level. The old query picked the newest 10 TRACE
        # rows, so one 8-node run filled the whole block with contentless
        # per-node rows ("success · 12s · $0.01"), and a run's real shape (did
        # it land? what did it cost?) was never visible. Collapse to <=5 runs
        # and carry the outcome payload the reader actually needs.
        #
        # The old payload also carried `reward_g = MAX(reward_g)`. That reward
        # is SATURATED — 5k+ traces pin it at 1.0 regardless of whether the
        # work landed, including the verifier@v1 "reward" that just echoes the
        # node_type. A constant 1.0 is not a success signal; it is circular
        # evidence that made every prior run read as a proven success (the very
        # defect similar_lessons flags). Ship a discriminating `outcome` derived
        # from what actually happened — an artifact landing and the pass/fail
        # mix — and drop the reward entirely.
        for r in con.execute("""
            SELECT COALESCE(run_id, trace_id) AS run_key,
                   COUNT(*) AS nodes,
                   SUM(CASE WHEN status NOT IN ('success', 'passed', 'ok') THEN 1 ELSE 0 END)
                       AS non_success,
                   SUM(COALESCE(cost_usd, 0)) AS cost_usd,
                   SUM(COALESCE(duration_ms, 0)) AS duration_ms,
                   MAX(created_at) AS last_at,
                   MAX(COALESCE(final_artifact_ref, '')) AS artifact_ref
            FROM execution_traces
            WHERE task_class = ? AND (? = '' OR run_id IS NULL OR run_id != ?)
            GROUP BY run_key
            ORDER BY last_at DESC LIMIT 5
        """, (task_class, cur_run, cur_run)).fetchall():
            nodes = int(r["nodes"] or 0)
            non_success = int(r["non_success"] or 0)
            artifact_ref = r["artifact_ref"] or ""
            if artifact_ref and non_success == 0:
                outcome = "landed"
            elif artifact_ref:
                outcome = f"landed with {non_success} non-success node(s)"
            elif non_success >= nodes and nodes:
                outcome = "failed (no artifact)"
            else:
                outcome = "no artifact"
            prior_runs.append({
                "cite": f"execution_traces/{r['run_key']}",
                "run_id": r["run_key"],
                "nodes": nodes,
                "non_success_nodes": non_success,
                "cost_usd": round(float(r["cost_usd"] or 0.0), 3),
                "duration_ms": int(r["duration_ms"] or 0),
                "outcome": outcome,
                "artifact_ref": artifact_ref,
                "created_at": r["last_at"]})
    except Exception as exc:
        _log_context_failure("prior_runs", exc)

    failure_modes = []
    try:
        for r in con.execute("""
            SELECT target, signal, suggested_change, confidence,
                   (task_class = '__cross_class__') AS is_cross_class
            FROM gradient_records
            WHERE ((task_class = ? OR target LIKE ?) OR task_class = '__cross_class__')
              AND confidence >= 0.6
            ORDER BY is_cross_class ASC, confidence DESC LIMIT 10
        """, (task_class, f"%{task_class}%")).fetchall():
            failure_modes.append({
                "cite": f"gradient_records/{r['target']}",
                "target": r["target"], "signal": r["signal"],
                "suggested_change": r["suggested_change"],
                "confidence": r["confidence"],
                "scope": "cross_class" if r["is_cross_class"] else task_class})
    except Exception as exc:
        _log_context_failure("gradient_records", exc)

    # Verified emergent patterns (judge-gate approved) — read-back of the
    # reflection judge-gate. ONLY status='approved' rows (those that cleared the
    # evidence/strength floor in reflection_verify_patterns); 'proposed' rows are
    # unverified self-diagnoses and are excluded to avoid memory confabulation
    # (Dixit 2026). Sibling of known_failure_modes. Opt-out MO_EMERGENT_INJECT=0;
    # cold-safe (empty/missing table → []).
    verified_emergent = []
    if os.environ.get("MO_EMERGENT_INJECT", "1") == "1":
        try:
            emg_limit = int(os.environ.get("MO_EMERGENT_INJECT_LIMIT", "3"))
        except ValueError:
            emg_limit = 3
        try:
            for r in con.execute("""
                SELECT pattern_id, cluster_label, feature_set_json,
                       strength_score, lesson_text, suggested_meta_adr
                FROM emergent_patterns
                WHERE status='approved'
                ORDER BY strength_score DESC, detected_at DESC LIMIT ?
            """, (emg_limit,)).fetchall():
                try:
                    feats = json.loads(r["feature_set_json"]) if r["feature_set_json"] else []
                except Exception:
                    feats = []
                verified_emergent.append({
                    "cite": f"emergent_patterns/{r['pattern_id']}",
                    "feature": feats[0] if feats else "emergent",
                    "cluster_label": r["cluster_label"],
                    "suggested_change": (r["lesson_text"] or r["suggested_meta_adr"] or ""),
                    "strength_score": r["strength_score"],
                    "scope": "emergent"})
        except Exception as exc:
            _log_context_failure("emergent_patterns", exc)

    similar_lessons = []
    try:
        # The planner's brief is {"task_class", "kickoff"}: without the kickoff text
        # the query was the bare task class, so every "similar" lesson was a
        # framework-meta match on the word "framework_edit".
        query_text = " ".join(filter(None, [
            brief.get("goal", "") if isinstance(brief, dict) else "",
            brief.get("title", "") if isinstance(brief, dict) else "",
            brief.get("description", "") if isinstance(brief, dict) else "",
            (brief.get("kickoff", "") or "")[:2000] if isinstance(brief, dict) else "",
            task_class]))

        for tbl, col, kind in (("bug_reports", "title", "bug"),
                               ("gradient_records", "signal", "gradient"),
                               ("learning_record", "title", "learning")):
            try:
                rows = con.execute(
                    f"SELECT rowid AS rid, * FROM {tbl} LIMIT 2000").fetchall()
            except sqlite3.OperationalError:
                continue
            docs = [(r[col] or "") for r in rows]
            scored = [
                (score, rows[index])
                for score, index in rank_raw(query_text, docs)
                if score >= _similar_lessons_floor()
            ]
            for s, r in scored[:3]:
                similar_lessons.append({
                    "cite": f"{tbl}/{r['rid']}", "kind": kind,
                    "score": round(s, 4), "title": (r[col] or "")[:200],
                    "suggested_fix": (r["suggested_fix"] if "suggested_fix" in r.keys()
                                      else r["suggested_change"]
                                      if "suggested_change" in r.keys() else "") or ""})
    except Exception as exc:
        _log_context_failure("similar_lessons", exc)

    user_prefs = {}
    try:
        cfg_path = os.path.join(context_env("MINI_ORK_HOME", ".mini-ork"),
                                "config", "user_preferences.json")
        user_prefs = json.load(open(cfg_path, encoding="utf-8"))
        user_prefs["cite"] = cfg_path
    except Exception as exc:
        _log_context_failure("user_preferences", exc)

    constraints, forbidden_fallbacks = [], []
    try:
        cfg_path = os.path.join(context_env("MINI_ORK_HOME", ".mini-ork"),
                                "config", "constraints.json")
        cfg = json.load(open(cfg_path, encoding="utf-8"))
        constraints = cfg.get("constraints", [])
        forbidden_fallbacks = cfg.get("forbidden_fallbacks", [])
    except Exception as exc:
        _log_context_failure("constraints", exc)
    con.close()

    # graph_context — failure-linked evidence for the same three sources the
    # prompt block reads. Init-before-try so the key survives any DB failure.
    graph_context = {"linked_gradients": [], "failure_hotspots": [],
                     "outstanding_blame": []}
    try:
        gc_db = _db_path(db)
        if os.environ.get("MO_GRAPH_CONTEXT", "1") == "1" and os.path.isfile(gc_db):
            gc_linked, gc_hotspots, gc_blame = _graph_context_rows(task_class, 5, gc_db)
            graph_context["linked_gradients"] = [
                {"cite": f"gradient_records/{r[0]}", "target": r[0],
                 "signal": r[1], "suggested_change": r[2], "confidence": r[3],
                 "target_class": r[4], "link_count": r[5]}
                for r in gc_linked]
            graph_context["failure_hotspots"] = [
                {"cite": f"failure_memory/{r[0]}/{r[1]}", "workflow_stage": r[0],
                 "failure_category": r[1], "count": r[2], "last_at": r[3],
                 "last_error": r[4]}
                for r in gc_hotspots]
            graph_context["outstanding_blame"] = [
                {"cite": f"defect_attributions/{r[0]}/{r[1]}", "lane": r[0],
                 "code_region": r[1], "task_class": r[2], "severity": r[3],
                 "penalty": r[4], "decay_halflife_days": r[5], "ts": r[6]}
                for r in gc_blame]
    except Exception as exc:
        _log_context_failure("graph_context", exc)

    pack = {
        "task_brief": {"content": brief, "cite": "task_brief_path"},
        "workflow_node": workflow_node,
        "verifier_contract": {"content": verifier_contract, "cite": "artifact_contract"},
        "prior_similar_runs": prior_runs,
        "known_failure_modes": failure_modes,
        "verified_emergent_patterns": verified_emergent,
        "similar_lessons": similar_lessons,
        "graph_context": graph_context,
        "user_preferences": user_prefs,
        "constraints": constraints,
        "forbidden_fallbacks": forbidden_fallbacks,
        "assembled_at": int(time.time()),
        "budget_tokens": budget,
    }
    provider = os.environ.get("MINI_ORK_SLICE_PROVIDER", "default")
    pack = SLICE_PROVIDERS.get(provider, slice_provider_default)(pack, budget)
    pack["tokens_estimated"] = approx_tokens(json.dumps(pack))
    return pack


# ── prompt-block emitters ────────────────────────────────────────────────────

# ── LIMBO: the retrieval count as a per-node parameter (arXiv 2609.14138) ────
#
# Retrieval injects memories into a prompt, and until now the count was a
# constant: every node in every run of every recipe got the same top-N of the
# same two learned-memory blocks. That is a spending decision made once and
# applied everywhere — the technique's exact complaint — and it is the wrong
# shape for a loop whose nodes differ enormously in what they have to do.
#
# What is implemented here is the ADDITIVE half only, and the omission is
# deliberate. LIMBO's reported win (~53% cost reduction) comes from trimming
# the cheap nodes; withheld memory is a chain on the agent, and the survey's
# own caution is that a budget which trims retrieval "will silently drop" the
# one memory a class of run depends on, invisibly in the average
# (rsi-techniques/47-limbo.md). So the count may only go UP, and only for the
# nodes whose output is a judgment rather than a mechanical transform.
#
# node_type, not lane, is the signal: a lane is a model binding and its cost is
# not a stable property across providers, while "this node has to judge the
# work against everything the loop has recorded" is exactly what node_type
# names. The lane is recorded on the ledger instead (see semantic.py's
# record_retrievals), which is what makes the spend attributable to a routing
# decision without budgeting against lane cost.

#: Nodes whose job is to judge or plan against the loop's accumulated record.
#: They are the ones that must not repeat a failure already written down, so
#: they get the deeper cut of the learned-memory blocks.
_JUDGMENT_NODE_TYPES = frozenset({"reviewer", "planner", "synthesizer"})

#: Memories a judgment node sees beyond the caller's limit.
_LIMBO_JUDGMENT_EXTRA = 4


def _limbo_enabled() -> bool:
    """LIMBO is ON by default; ``MO_LIMBO_BUDGET=0`` restores the flat limit
    verbatim. Opt-out, never opt-in — the same shape as this repo's other
    default-on capabilities."""
    return os.environ.get("MO_LIMBO_BUDGET", "1").strip().lower() not in (
        "0", "false", "no", "")


def _limbo_limit(node_type: str, base: int) -> int:
    """Retrieval count for one node: ``base``, raised for judgment nodes.

    Never returns less than ``base``, so no node is starved relative to the
    behaviour this replaced and a caller that needs its own limit honoured
    keeps it. ``base <= 0`` is passed through untouched — "no memories" is a
    caller decision, not one to inflate.
    """
    if base <= 0 or not _limbo_enabled():
        return base
    if (node_type or "").strip().lower() in _JUDGMENT_NODE_TYPES:
        return base + _LIMBO_JUDGMENT_EXTRA
    return base


# ── per-lesson holdout ──────────────────────────────────────────────────────

# Every lesson the loop has ever learned is in-sample for the run that
# learned it, so a "held-out" score measures nothing: the guidance the node
# was given is the same guidance it is graded against. A deterministic slice
# of the lessons is therefore withheld from the prompt and graded on its own.
_LESSON_HOLDOUT_RATE_DEFAULT = 0.10
_LESSON_HOLDOUT_RATE_MAX = 0.5
_LESSON_NONE_RATE_DEFAULT = 0.05


def _lesson_holdout_rate() -> float:
    """The fraction of lessons withheld from the prompt.

    ``MO_LESSON_HOLDOUT_RATE`` is the operator's dial: ``0`` turns the holdout
    off entirely, and anything above ``0.5`` is clamped back to it — half the
    lessons withheld is the most a prompt can lose and still be a prompt. An
    unparseable value falls back to the default rather than failing the
    render: a typo in an env var must not cost a node its guidance.
    """
    try:
        rate = float(context_env("MO_LESSON_HOLDOUT_RATE",
                                 str(_LESSON_HOLDOUT_RATE_DEFAULT)))
    except (TypeError, ValueError):
        return _LESSON_HOLDOUT_RATE_DEFAULT
    return min(max(rate, 0.0), _LESSON_HOLDOUT_RATE_MAX)


def lesson_run_id() -> str:
    """The run whose prompt is being rendered, or ``""`` outside a run.

    Falls back to the run directory's name exactly like the ledger writer
    (``execute_handlers._write_learned_record``), so the arm a prompt was
    rendered under and the run the ledger files it under are the same run.
    """
    run_id = context_env("MINI_ORK_RUN_ID", "").strip()
    if run_id:
        return run_id
    return os.path.basename(context_env("MINI_ORK_RUN_DIR", "").rstrip(os.sep))


def _bucket(key: str) -> float:
    """A stable position in [0, 1] — the shape ``context_v2.in_holdout`` uses."""
    return int(hashlib.sha1(key.encode("utf-8")).hexdigest()[:8], 16) / 0xFFFFFFFF


def run_gets_no_lessons(run_id: str) -> bool:
    """True when this run belongs to the small arm that is given no lessons.

    The per-lesson arm answers "does this lesson help, on top of the others?".
    Only a run with none of them answers "do lessons help at all?".
    ``MO_LESSON_NONE_RATE`` is the share of runs (default 0.05); ``0`` turns
    this arm off, and ``MO_LESSON_HOLDOUT_RATE=0`` turns both off.
    """
    if not run_id or _lesson_holdout_rate() <= 0.0:
        return False
    try:
        rate = float(context_env("MO_LESSON_NONE_RATE",
                                 str(_LESSON_NONE_RATE_DEFAULT)))
    except (TypeError, ValueError):
        rate = _LESSON_NONE_RATE_DEFAULT
    return _bucket(f"no-lesson:{run_id}") < min(max(rate, 0.0),
                                                _LESSON_HOLDOUT_RATE_MAX)


def lesson_held_out(kind: str, lesson_id: str, *,
                    rate: float | None = None, run_id: str = "") -> bool:
    """The per-lesson arm predicate — the one source of the flag.

    The draw is over (run, lesson). It used to be over the lesson alone, which
    withheld a lesson from every run or from none: one lesson never had both a
    shown and a hidden side, so its own effect could not be measured however
    long the ledger grew. It is per run and not per node because the nodes of a
    run feed each other — a lesson shown to the implementer reaches a reviewer
    it was hidden from through the diff.

    Without ``run_id`` (a preview outside any run) the old id-only bucket
    answers, so the same preview always renders the same text.
    """
    if rate is None:
        rate = _lesson_holdout_rate()
    else:
        rate = min(max(float(rate), 0.0), _LESSON_HOLDOUT_RATE_MAX)
    if rate <= 0.0:
        return False
    lesson_id = str(lesson_id or "").strip()
    if not lesson_id:
        return False
    key = f"{kind}:{lesson_id}"
    return _bucket(f"{run_id}|{key}" if run_id else key) < rate


def _lesson_held_out(kind: str, lesson_id: str, run_id: str | None = None) -> bool:
    """True when this lesson is withheld from this run, by either arm.

    The kind is part of the hashed string because the same id read through two
    different channels (a gradient and a theme) is two different lessons.
    """
    run_id = lesson_run_id() if run_id is None else run_id
    return run_gets_no_lessons(run_id) or lesson_held_out(
        kind, lesson_id, run_id=run_id)


def _lesson_reserved(sources: list[dict] | None, kind: str,
                     lesson_id: str) -> bool:
    """True when this lesson is withheld from the prompt.

    The reservation is only taken when the caller supplied a ``sources`` sink.
    A withheld lesson that nobody can record is a silent degradation of the
    prompt: the node would see less guidance and nothing would say why. The
    paths that put a lesson in front of a model all supply the sink — the
    planner prompt, the node prompt path (``_learned_block``) and the Rules-tab
    preview, which exists to show exactly what a node would receive — so the
    producer that records the held-out injection stays live. A render with no
    sink (the audit-only ``context-pack.json``) withholds nothing.

    This makes ``sources`` a selection input, not only an observation: with a
    sink, the block it renders is the block the caller is told about.
    """
    if sources is None:
        return False
    return _lesson_held_out(kind, lesson_id)


def _record_held_out(sources: list[dict] | None, kind: str,
                     lesson_id: str) -> None:
    """Note a reserved lesson on the ``sources`` out-param.

    The reserved lesson never reaches the prompt; the out-param is how the
    writer learns it existed, so the ledger can record a held-out injection
    instead of silently recording nothing. Appended once per lesson: the
    semantic channel and its static fallback select from the same pool, and a
    lesson reserved in both must not be reported twice.
    """
    if sources is None:
        return
    lesson_id = str(lesson_id or "").strip()
    if not lesson_id:
        return
    for src in sources:
        if (isinstance(src, dict) and src.get("held_out")
                and src.get("kind") == kind
                and str(src.get("id")) == lesson_id):
            return
    sources.append({"kind": kind, "id": lesson_id, "held_out": True})


def failure_modes_md(task_class: str, limit: int = 5, db: str | None = None,
                     *, node_type: str = "", lane: str = "",
                     node_id: str = "",
                     sources: list[dict] | None = None,
                     read_only: bool = False,
                     include_themes: bool = True) -> str:
    """The "Learned failure modes" block; '' when no learnings. Includes the
    project-scope filter: framework-internal targets are stripped when
    MO_TARGET_CWD is set and differs from MINI_ORK_ROOT.

    `node_type` sets the LIMBO retrieval count (see ``_limbo_limit``); `lane`
    and `node_id` are recorded on the retrieval ledger so the memory spend this
    block costs is attributable. All three default to today's flat behaviour.

    `sources` is an out-param: when supplied, one dict is appended per row that
    was actually injected, in prompt order, plus one ``{"kind", "id",
    "held_out": True}`` dict per lesson the holdout reserved.

    A deterministic slice of the lessons is held out of the prompt
    (``_lesson_reserved``): every lesson the loop has learned is otherwise
    in-sample, so a "held-out" score measures nothing. The reserved lesson is
    omitted from the markdown and reported through `sources` instead, which is
    how the writer records a held-out injection on the ledger. The reservation
    is only taken where it can be recorded — a render with no `sources` sink
    withholds nothing, so its markdown stays byte-identical to the same call
    with a list. Every production render path supplies the sink.

    `read_only` renders the same block without touching the store — no
    retrieval is logged and no mirror is written or swept (see
    ``semantic_lessons_md``). A preview render passes it; a node assembling its
    own prompt does not.

    `include_themes=False` omits the induced-themes section and nothing else.
    The v2 arm renders those same verified themes in its own block, so passing
    False there is what keeps a lesson from reaching one prompt twice; every
    other section is byte-identical either way.
    """
    limit = _limbo_limit(node_type, limit)
    dbp = _db_path(db)
    if not os.path.isfile(dbp):
        return ""
    strip_framework = False
    tgt, root = context_env("MO_TARGET_CWD", ""), context_env("MINI_ORK_ROOT", "")
    if tgt and root:
        try:
            strip_framework = os.path.realpath(tgt) != os.path.realpath(root)
        except OSError:
            strip_framework = False
    con = sqlite3.connect(dbp)
    con.execute("PRAGMA busy_timeout=5000")
    try:
        # Raw gradients are EVIDENCE for verification, not verified guidance:
        # the extractor's own confidence self-rating (>= 0.6) is not a
        # verification (user rule 2026-10-07). They are injected only when the
        # operator explicitly opts back in — default unset == off.
        rows = []
        if os.environ.get("MO_INJECT_UNVERIFIED", "") == "1":
            try:
                rows = con.execute("""
                    SELECT gradient_id, target, signal, suggested_change
                    FROM gradient_records
                    WHERE (task_class = ? OR target LIKE ?) AND confidence >= 0.6
                    ORDER BY confidence DESC, created_at DESC LIMIT ?
                """, (task_class, f"%{task_class}%",
                      limit * 4 if strip_framework else limit)).fetchall()
            except sqlite3.OperationalError:
                rows = []
    finally:
        con.close()
    if strip_framework:
        rows = [r for r in rows
                if not r[1].startswith(FRAMEWORK_INTERNAL_PREFIXES)][:limit]
    else:
        rows = rows[:limit]
    out = []
    if rows:
        block = []
        for gradient_id, target, signal, change in rows:
            if _lesson_reserved(sources, "gradient", gradient_id):
                _record_held_out(sources, "gradient", gradient_id)
                continue
            block.append(f"- [{target}] {signal.strip()}")
            block.append(f"  Suggested fix (not verified as applied): {change.strip()}")
            if sources is not None:
                sources.append({
                    "kind": "gradient",
                    "id": gradient_id,
                    "target": target,
                    "signal": signal,
                    "suggested_change": change,
                })
        # A section whose every row was reserved says nothing; it is dropped
        # rather than rendered as an empty header.
        if block:
            out.append("--- Learned failure modes (from prior runs of this task class) ---")
            out.append("Avoid repeating these known issues:")
            out.extend(block)
            out.append("--- /learned failure modes ---")

    # Verified theme lessons — the loop-verified complement to the raw gradient
    # block above (user rule 2026-10-07). Uses the same post-LIMBO ``limit``.
    # ``include_themes=False`` skips this section only; a caller that renders
    # the themes elsewhere (the v2 arm) must not also receive them here.
    if include_themes:
        verified = _verified_theme_lessons(dbp, task_class, limit, sources=sources)
        if verified:
            out.append(verified)

    # Verified emergent patterns (judge-gate approved) — read-back into the
    # prompt. ONLY status='approved' rows (cleared the evidence/strength floor
    # in reflection_verify_patterns); 'proposed' self-diagnoses excluded
    # (memory-confabulation guard, Dixit 2026). Opt-out MO_EMERGENT_INJECT=0;
    # cold-safe (empty/missing table → nothing).
    if os.environ.get("MO_EMERGENT_INJECT", "1") == "1":
        try:
            emg_limit = int(os.environ.get("MO_EMERGENT_INJECT_LIMIT", "3"))
        except ValueError:
            emg_limit = 3
        emg_limit = _limbo_limit(node_type, emg_limit)
        # The semantic channel owns this block when it can serve it: it ranks
        # the same approved patterns by earned utility rather than the static
        # strength_score, and closes the retrieval loop while it is there. An
        # unavailable or opted-out channel degrades to the static ordering —
        # never to nothing, because the lessons are still evidence.
        block = semantic_lessons_md(task_class, emg_limit, db=dbp,
                                    lane=lane, node_id=node_id,
                                    sources=sources, read_only=read_only)
        if not block:
            block = _static_emergent_block(dbp, emg_limit, task_class=task_class,
                                           sources=sources)
        if block:
            out.append(block)

    return "\n".join(out)


def _verified_theme_lessons(dbp: str, task_class: str, limit: int,
                            sources: list[dict] | None = None) -> str:
    """Induced theme lessons for ``task_class``; '' when there are none.

    Selection is delegated to ``themes.select_verified_themes`` — the same
    selector ``context_v2.verified_themes`` uses — so both readers agree on
    which themes a run sees and in what order: own task class first, then a
    class that is one member of a comma-joined set, then the legacy ``'*'``
    wildcard only for leftover slots.

    A row counts as verified when it carries ``status='verified'``, is a
    ``kind='task'`` theme, has a non-blank authored ``lesson_text`` (written
    by grounded pattern induction, never invented here), and has a non-NULL
    ``task_class``.

    Cold-safe by construction: missing table or columns is no section and no
    error — this runs on the prompt-injection path, where a raise would abort
    a dispatch whose spend already happened. A ``limit <= 0`` emits nothing.

    A theme the holdout reserves is left out of the block and reported on
    ``sources`` instead (``_lesson_reserved``).
    """
    if limit <= 0:
        return ""
    con = sqlite3.connect(dbp)
    con.execute("PRAGMA busy_timeout=5000")
    try:
        rows = themes.select_verified_themes(con, task_class, int(limit))
    finally:
        con.close()
    if not rows:
        return ""
    out = [
        f"--- Lessons induced from prior runs ({task_class}; "
        f"guardrail-checked, effect not yet measured) ---"
    ]
    rendered = 0
    for row in rows:
        if _lesson_reserved(sources, "theme", row["theme_id"]):
            _record_held_out(sources, "theme", row["theme_id"])
            continue
        rendered += 1
        out.append(f"- {row['lesson_text']}  (seen in {row['n_runs']} runs)")
        if sources is not None:
            sources.append({"kind": "theme", "id": row["theme_id"],
                            "text": row["lesson_text"]})
    if not rendered:
        # Every selected theme was reserved: an empty section is noise.
        return ""
    out.append("--- /induced lessons ---")
    return "\n".join(out)


# ── emergent-pattern read-back (static + utility-ranked) ─────────────────────

# A pattern's task class is carried by its cluster label, which the
# deterministic miner renders as prose ("cluster: task_class=code_fix
# status=failure (freq=11 in window)"). Migration 0077 promotes it to
# `emergent_patterns.task_class` and backfills it with this same parse; the
# read-back prefers the column and falls back to the label, so a database that
# predates the migration scopes identically. Selection that ignores the class
# is how a code_fix reviewer ended up reading __classify__ and __reflect__
# patterns: 72% of injections were cross-class.
_CLASS_MARKER = "task_class="
# A `__`-prefixed class names a framework-internal stage, not a run's work.
# Those patterns are the loop's own bookkeeping and are never offered as
# cross-class guidance.
_INTERNAL_CLASS_PREFIX = "__"
# How many other-class patterns a class-scoped read may top up with when the
# run's own class is thin. Default 1: enough that a cold class is not shown
# nothing, few enough that the block stays about this run's work.
_CROSS_CLASS_MAX_ENV = "MO_PATTERN_CROSS_CLASS_MAX"
_CROSS_CLASS_MAX_DEFAULT = 1


def pattern_task_class(cluster_label: str | None) -> str | None:
    """The task class a cluster label carries; ``None`` when it carries none.

    The class is the token after ``task_class=`` up to the next space (or to
    the end of the label). A label with no such token — or an empty one — has
    no class: ``None``, never ''. Internal classes (``__classify__``,
    ``__reflect__``) parse like any other; excluding them is selection's job,
    not the parse's.

    Three writers must agree on what a class is, so the parse lives here:
    ``db/migrations/0077_emergent_pattern_task_class.sql`` backfills the column
    with the same parse in SQL, and ``mini_ork/learning/reflection_pipeline``
    calls this function to fill the column on insert.
    """
    label = cluster_label or ""
    idx = label.find(_CLASS_MARKER)
    if idx < 0:
        return None
    rest = label[idx + len(_CLASS_MARKER):]
    token = rest.split(" ", 1)[0].strip()
    return token or None


def _cross_class_max() -> int:
    """``MO_PATTERN_CROSS_CLASS_MAX`` — other-class rows a scoped read may add.

    Default 1. An unparseable value takes the default; a negative one clamps to
    0, which is the fail-closed setting: own-class rows only.
    """
    try:
        cap = int(os.environ.get(_CROSS_CLASS_MAX_ENV, _CROSS_CLASS_MAX_DEFAULT))
    except (TypeError, ValueError):
        cap = _CROSS_CLASS_MAX_DEFAULT
    return max(0, cap)


def _approved_rows_with_class(dbp: str) -> list[tuple[tuple, str | None]]:
    """Approved rows, strongest first, each paired with its resolved class.

    Each element is ``(5-tuple, class)`` where the 5-tuple is the shape every
    reader of ``_approved_emergent_rows`` unpacks. The class comes from the
    ``task_class`` column when there is one and it is non-blank, and from the
    label otherwise — a database predating 0077, or a row an older pipeline
    wrote into a migrated one, then scopes exactly as a backfilled one does.

    Cold-safe: a missing table, or one predating any of these columns, is an
    empty list and not an error — this runs on the prompt-injection path. Both
    ``lesson_text`` (0056) and ``task_class`` (0077) are probed rather than
    assumed: a database that predates either must keep the whole block it has
    today, losing only what it does not have.
    """
    con = sqlite3.connect(dbp)
    con.execute("PRAGMA busy_timeout=5000")
    try:
        try:
            cols = {row[0] for row in con.execute(
                "SELECT name FROM pragma_table_info('emergent_patterns')")}
        except sqlite3.OperationalError:
            return []
        if not cols:
            return []
        select = (
            "pattern_id, cluster_label, feature_set_json, strength_score, "
            + ("lesson_text" if "lesson_text" in cols else "NULL")
            + ", "
            + ("task_class" if "task_class" in cols else "NULL")
        )
        try:
            raw = con.execute(
                f"SELECT {select} FROM emergent_patterns WHERE status='approved' "
                "ORDER BY strength_score DESC, detected_at DESC"
            ).fetchall()
        except sqlite3.OperationalError:
            return []
    finally:
        con.close()
    out: list[tuple[tuple, str | None]] = []
    for pid, label, feats, strength, lesson, stored_class in raw:
        cls = (stored_class or "").strip() or pattern_task_class(label)
        out.append(((pid, label, feats, strength, lesson), cls))
    return out


def _is_cross_class(cls: str | None, task_class: str) -> bool:
    """True when ``cls`` is a class a scoped read may borrow from the top-up.

    Never the run's own class (those are selected outright), never an internal
    ``__``-prefixed class, and never NULL/blank: an unknown class is not a
    class, and the loop's own bookkeeping is not guidance about the work.
    """
    return bool(cls) and cls != task_class and not cls.startswith(
        _INTERNAL_CLASS_PREFIX)


def _cross_class_topup_size(own_count: int, limit: int | None) -> int:
    """How many other-class rows the top-up may add.

    Capped by ``MO_PATTERN_CROSS_CLASS_MAX`` and, when the caller named one, by
    the room left under ``limit`` — the top-up fills a thin block, it does not
    overrun the budget the caller set for it.
    """
    cap = _cross_class_max()
    if limit is not None:
        cap = min(cap, max(0, limit - own_count))
    return cap


def _cross_class_topup(rows: list[tuple[tuple, str | None]], task_class: str,
                       own_count: int, limit: int | None) -> list[tuple]:
    """The strongest non-internal other-class rows, at most the capped size."""
    size = _cross_class_topup_size(own_count, limit)
    if size <= 0:
        return []
    return [r for r, cls in rows if _is_cross_class(cls, task_class)][:size]


def _emergent_pool(dbp: str, task_class: str | None = None,
                   limit: int | None = None) -> tuple[list[tuple], bool]:
    """The approved-pattern pool for a run, and whether class scoping applied.

    Returns ``(rows, class_scoped)``, rows being the 5-tuples
    ``_approved_emergent_rows`` returns. ``class_scoped`` says which pool they
    came from; ``semantic_lessons_md`` keys its win/loss bookkeeping off it,
    because only scoped selection creates the separate pool the ``#tc1`` era
    exists to isolate.

    ``task_class=None`` keeps today's unconditional contract: every approved
    row, strongest first — what the other readers (reflections, JSON pack
    entries) want.

    With a class, the pool is that class's rows first, in strength order, then
    at most ``MO_PATTERN_CROSS_CLASS_MAX`` (default 1) non-internal rows of
    other classes — and that top-up is offered only while the own-class rows
    are fewer than ``limit``, the caller's own budget for this block.

    A class no row carries has no scoped pool to offer; the read degrades to
    the unscoped one rather than to nothing, because the lessons are still
    evidence and a database whose patterns all predate classification would
    otherwise lose its whole block to a scoping change. ``class_scoped`` is
    False there, as it is for ``task_class=None``.
    """
    rows = _approved_rows_with_class(dbp)
    if task_class is None:
        return [r for r, _cls in rows], False

    own = [r for r, cls in rows if cls == task_class]
    if own:
        return own + _cross_class_topup(rows, task_class, len(own), limit), True

    cross = [r for r, cls in rows if _is_cross_class(cls, task_class)]
    if not cross:
        return [r for r, _cls in rows], False
    return cross[:_cross_class_topup_size(0, limit)], True


def _approved_emergent_rows(dbp: str, task_class: str | None = None,
                            limit: int | None = None) -> list[tuple]:
    """Approved (judge-gated) emergent patterns, strongest first.

    Returns 5-tuples ``(pattern_id, cluster_label, feature_set_json,
    strength_score, lesson_text)``.

    ``task_class=None`` is every approved row — the pre-scoping contract, kept
    for the readers that want it. With a class, the run's own rows come first
    and a capped, non-internal cross-class top-up may follow; ``_emergent_pool``
    holds the whole rule. ``limit`` is the caller's budget for the block it is
    assembling and bounds the top-up only — every caller truncates its own
    output — so ``None`` means the caller imposed no budget.

    Cold-safe: a missing table, or one predating any of these columns, is an
    empty list and not an error.
    """
    return _emergent_pool(dbp, task_class, limit)[0]


def _emergent_text(
    feature_set_json: str | None,
    cluster_label: str | None,
    lesson_text: str | None = None,
) -> str:
    """The one-line form of a pattern.

    An authored ``lesson_text`` wins when present; otherwise the pattern reads
    as `[feat] label`. Shared by the static block and the semantic mirror so a
    memory reads exactly as the pattern it came from.

    The label is the cluster key the deterministic miner rendered as prose — a
    frequency count, not guidance. It is kept only as the fallback for the
    patterns no model has read yet, which on any database predating the
    induction stage is all of them.
    """
    lesson = (lesson_text or "").strip()
    if lesson:
        return lesson
    try:
        feats = json.loads(feature_set_json) if feature_set_json else []
    except Exception:
        feats = []
    feat = feats[0] if feats else "emergent"
    return f"[{feat}] {(cluster_label or '').strip()}"


def _static_emergent_block(dbp: str, limit: int, *,
                           task_class: str | None = None,
                           sources: list[dict] | None = None) -> str:
    """Strength-ordered read-back — the pre-semantic behaviour, kept as the
    degradation path. Ordering is unchanged; only the LIMIT moved to Python.

    ``task_class`` scopes the pool to the run's own class, plus the capped
    non-internal cross-class top-up (``_emergent_pool``); ``None`` keeps the
    old unscoped read.

    Approved patterns whose ``lesson_text`` is NULL/blank are skipped by
    default: the prompt as published must only carry authored guidance, never
    a frequency count (Trace2Skill 2603.25158 — judgement-gated lesson is the
    one a model read and signed). Opt-out
    ``MO_EMERGENT_INJECT_UNLESSONED=1`` restores the prior "inject every
    approved row" behaviour. The block is omitted — not emitted with an
    empty header — when nothing remains.

    A pattern the holdout reserves is left out of the block and reported on
    ``sources`` instead (``_lesson_reserved``); the ranking happens first, so
    a reserved pattern does not let another one take its place.
    """
    unlessoned = os.environ.get("MO_EMERGENT_INJECT_UNLESSONED", "0") == "1"
    rows = _approved_emergent_rows(dbp, task_class=task_class, limit=limit)
    if not unlessoned:
        rows = [r for r in rows if (r[4] or "").strip()]
    rows = rows[:limit]
    if not rows:
        return ""
    lines = ["--- Lessons from recurring patterns (prior runs) ---"]
    rendered = 0
    for pattern_id, label, feats, _strength, lesson in rows:
        if _lesson_reserved(sources, "pattern", pattern_id):
            _record_held_out(sources, "pattern", pattern_id)
            continue
        rendered += 1
        text = _emergent_text(feats, label, lesson)
        lines.append(f"- {text}")
        if sources is not None:
            sources.append({
                "kind": "pattern",
                "id": pattern_id,
                "text": text,
            })
    if not rendered:
        # Every selected pattern was reserved: an empty section is noise.
        return ""
    lines.append("--- /lessons from recurring patterns ---")
    return "\n".join(lines)


def memory_backend_statement(backend: str | None = None,
                             fallback_reason: str = "") -> str:
    """One line naming the memory backend that served the recalled-memory section.

    Design of record §5: "The prompt section that carries recalled memory states
    it in one line, so a memory-poor run is visible rather than mistaken for a
    memory-less problem." Derived from ``MO_MEMORY_BACKEND`` without a probe —
    S1 leaves the live read path on SQLite, so an unset/auto selection states
    ``sql``, the store the prompt actually read.
    """
    if backend is None:
        choice = (os.environ.get("MO_MEMORY_BACKEND") or "auto").strip().lower()
        backend = choice if choice in ("cn", "sql") else "sql"
    line = f"Memory backend: {backend}"
    if fallback_reason:
        line += f" (fallback: {fallback_reason})"
    return line + "."


def semantic_lessons_md(task_class: str, limit: int = 5, db: str | None = None,
                        *, lane: str = "", node_id: str = "",
                        sources: list[dict] | None = None,
                        read_only: bool = False) -> str:
    """The emergent-pattern block, ranked by earned utility (SimUtil-UCB).

    Same rows, same shape as `_static_emergent_block` — different order. The
    channel mirrors each approved pattern into the semantic store under a key
    derived from its `pattern_id` (so a pattern is one memory, however alike it
    reads to another), sweeps finished runs to resolve retrievals already in
    flight, then ranks the mirrors by `strength_score` adjusted for what each
    has actually earned.

    `strength_score` is the prior, not the query: it is a measured frequency,
    so it still decides *which* patterns are eligible — but it is the only
    thing doing so today, and it cannot know whether a pattern helped. Utility
    and exploration reorder inside that gate. An untried scope reproduces the
    static block exactly, so this is a non-regressive default; from then on
    the block also samples eligible patterns nobody has tried, which is the
    only way they ever get evidence.

    `lane` and `node_id` are passed through to the retrieval ledger so the
    spend this call incurs is attributable to the decision that caused it
    (LIMBO, arXiv 2609.14138). They do not affect which memories are chosen.

    The pool is the run's task class first, plus the capped non-internal
    cross-class top-up (`_emergent_pool`) — the same scoping the static block
    applies, so both paths select from one pool. The memory scope key carries a
    `#tc1` suffix (`f"{task_class or 'generic'}#tc1"`) so a memory's win/loss
    history from the scoped era is never mixed with the unscoped era's: the
    pools differ, so their earning records must. A read that could not be
    scoped — no class given, or a store whose patterns carry none — keeps the
    legacy key, because its pool IS the unscoped pool and moving the key would
    strand a track record that still describes exactly what is being read.

    `read_only=True` renders the block without touching the store at all: no
    finished-run sweep, no mirror upsert, no retrieval row. Each approved
    pattern is looked up by key and only the mirrors that already exist are
    ranked, so on a database whose mirrors are current the order is exactly the
    one a run would see — while a store with no mirrors yet yields '' and the
    static block takes over upstream. A preview render is the caller this
    exists for: reading must never write (kickoff "Rules" tab §3/§4).

    Returns '' when the channel is opted out, unavailable, or has nothing to
    say — the caller decides what to fall back to.

    A pattern the holdout reserves is ranked like any other and then left out
    of the block, and it earns no retrieval row: it was never retrieved, and
    logging one would credit a memory for a lesson the node never saw. It is
    reported on ``sources`` instead (``_lesson_reserved``).
    """
    from mini_ork import memory as semantic

    if os.environ.get("MO_SEMANTIC_INJECT", "1") != "1":
        return ""
    dbp = _db_path(db)
    if not os.path.isfile(dbp):
        return ""
    rows, class_scoped = _emergent_pool(dbp, task_class, limit)
    if not rows:
        return ""

    # Skip approved patterns whose `lesson_text` is NULL/blank — only an
    # authored lesson is guidance; a cluster statistic masquerading as a
    # lesson is the defect (Trace2Skill 2603.25158). Opt-out
    # MO_EMERGENT_INJECT_UNLESSONED=1 keeps the prior behaviour. Done here in
    # the injection path so `_approved_emergent_rows` stays a pure read —
    # other readers (reflections, JSON pack entries) want every approved row
    # regardless of authoring.
    unlessoned = os.environ.get("MO_EMERGENT_INJECT_UNLESSONED", "0") == "1"
    if not unlessoned:
        rows = [r for r in rows if (r[4] or "").strip()]
    if not rows:
        return ""

    # The scope key of the pool this read actually selected from. A scoped read
    # starts the `#tc1` era: its pool is not the pool the unscoped era's
    # win/loss history was earned against, so the two must not be averaged
    # together. A read that could not be scoped keeps the legacy key.
    base_scope = task_class or "generic"
    scope = f"{base_scope}#tc1" if class_scoped else base_scope
    try:
        if not read_only:
            # Close the loop before reading. A run that already finished has its
            # verdict sitting in execution_traces, and a retrieval left pending
            # counts toward `uses` forever with no chance of a win — so failing to
            # sweep here would silently decay every memory the run used. A
            # read-only render must not sweep: the sweep resolves *other* runs'
            # pending rows, which is a write regardless of who is asking.
            semantic.resolve_finished_runs(db_path=dbp)

        candidates = []
        # memory_id → pattern_id: the only way each ranked memory can be traced
        # back to the originating pattern once the retrieval ledger has stripped
        # the upstream identity.
        memory_to_pattern = {}
        for pattern_id, label, feats, strength, lesson in rows:
            if read_only:
                # Rank the mirror that already exists; never create one. A
                # pattern with no mirror yet is simply not a candidate here.
                memory_id = semantic.lookup_key(
                    scope=scope, key=str(pattern_id), db_path=dbp)
                if memory_id is None:
                    continue
            else:
                memory_id = semantic.upsert(
                    _emergent_text(feats, label, lesson),
                    scope=scope,
                    key=str(pattern_id),
                    db_path=dbp,
                )
            memory_to_pattern[int(memory_id)] = pattern_id
            candidates.append((int(memory_id), float(strength or 0.0)))
        if not candidates:
            # No mirror to rank (a store that has never injected, read-only).
            # Fall back rather than emit an empty-bodied block.
            return ""

        ordered = semantic.rank_with_prior(
            candidates, scope=scope, top_k=limit, db_path=dbp,
        )

        # Split the ranked hits into the ones the prompt gets and the ones the
        # holdout reserves. The split happens AFTER the ranking: filtering the
        # candidate pool first would let a different lesson take the reserved
        # one's place, and the reserved lesson would no longer be the lesson
        # that would otherwise have been shown.
        delivered, reserved = [], []
        for hit in ordered:
            pattern_id = memory_to_pattern.get(hit["memory_id"], "")
            if _lesson_reserved(sources, "pattern", pattern_id):
                reserved.append((hit, pattern_id))
            else:
                delivered.append((hit, pattern_id))

        # Log the retrieval only when the caller is inside a run: an
        # unattributable retrieval can never be resolved to a win, so writing
        # one would depress this memory's utility for no information gained.
        # A reserved lesson was never retrieved, so it earns no retrieval row:
        # logging one would credit a memory for a lesson the node never saw.
        run_id = "" if read_only else context_env("MINI_ORK_RUN_ID", "")
        if run_id and delivered:
            semantic.record_retrievals(
                [hit["memory_id"] for hit, _pid in delivered],
                scope=scope,
                run_id=run_id,
                task_class=task_class or "",
                lane=lane,
                node_id=node_id,
                db_path=dbp,
            )

        for _hit, pattern_id in reserved:
            _record_held_out(sources, "pattern", pattern_id)

        lines = ["--- Lessons from recurring patterns (prior runs) ---"]
        for hit, _pattern_id in delivered:
            # Credit is only ever claimed, never speculated: a retrieval whose
            # run has not reported yet says nothing about this memory, so it
            # gets no suffix rather than an implied "helped 0/N".
            suffix = ""
            if hit["wins"] > 0:
                suffix = f"  (helped {hit['wins']}/{hit['uses']} retrievals)"
            lines.append(f"- {hit['text']}{suffix}")
            if sources is not None:
                sources.append({
                    "kind": "pattern",
                    "id": _pattern_id,
                    "text": hit["text"],
                })
        if not delivered:
            # Every ranked pattern was reserved: an empty section is noise.
            return ""
        lines.append("--- /lessons from recurring patterns ---")
        return "\n".join(lines)
    except Exception:
        # Any failure here degrades to the static block upstream. The prompt
        # path must never break because the ranking layer could not run.
        return ""


def prior_runs_md(task_class: str, limit: int = 5, db: str | None = None) -> str:
    """Per-RUN prior-outcome memory block; '' when no prior runs."""
    dbp = _db_path(db)
    if not os.path.isfile(dbp):
        return ""
    cur_run = context_env("MINI_ORK_RUN_ID", "")
    con = sqlite3.connect(dbp)
    con.execute("PRAGMA busy_timeout=5000")
    try:
        rows = con.execute("""
            SELECT COALESCE(run_id, trace_id) AS run_key,
                   COUNT(*) AS nodes,
                   SUM(CASE WHEN status NOT IN ('success','running') THEN 1 ELSE 0 END) AS failed_nodes,
                   SUM(COALESCE(cost_usd, 0)) AS total_cost,
                   SUM(COALESCE(duration_ms, 0)) AS total_dur_ms,
                   MAX(created_at) AS last_at
            FROM execution_traces
            WHERE task_class = ? AND (? = '' OR run_id IS NULL OR run_id != ?)
            GROUP BY run_key ORDER BY last_at DESC LIMIT ?
        """, (task_class, cur_run, cur_run, limit)).fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        con.close()
    if not rows:
        return ""
    n_ok = sum(1 for r in rows if (r[2] or 0) == 0)
    out = ["--- Prior runs of this task class (memory) ---",
           f"{len(rows)} most recent: {n_ok} clean / {len(rows) - n_ok} with failures. "
           "Calibrate plan scope and verifier strictness against these outcomes:"]
    for run_key, nodes, failed, cost, dur_ms, _last_at in rows:
        outcome = "success" if (failed or 0) == 0 else f"{failed}/{nodes} nodes failed"
        cost_s = f"${cost:.2f}" if isinstance(cost, (int, float)) else "?"
        dur_s = f"{int(dur_ms) // 1000}s" if isinstance(dur_ms, (int, float)) else "?"
        out.append(f"- {run_key}: {outcome} ({nodes} nodes, cost {cost_s}, {dur_s})")
    out.append("--- /prior runs ---")
    return "\n".join(out)


def _graph_context_rows(task_class: str, limit: int, dbp: str,
                        strip_framework: bool = False) -> tuple[list, list, list]:
    """The three graph-context sources over one cold-safe connection.

    Shared by graph_context_md and context_assemble so the prompt block and the
    pack entry can never disagree. Each query degrades to [] on its own
    sqlite3.OperationalError — a missing table is the expected case for
    failure_links, which reflection_pipeline creates on demand rather than
    db/init.sh. The failure_links JOIN is deliberately INNER: gradient_id is
    nullable, and a LEFT JOIN would surface null-target rows.
    """
    linked: list = []
    hotspots: list = []
    blame: list = []
    con = sqlite3.connect(dbp)
    con.execute("PRAGMA busy_timeout=5000")
    try:
        try:
            linked = con.execute("""
                SELECT g.target, g.signal, g.suggested_change, g.confidence,
                       g.task_class AS target_class, COUNT(*) AS link_count
                  FROM failure_links fl
                  JOIN gradient_records g ON g.gradient_id = fl.gradient_id
                 WHERE fl.task_class = ?
                 GROUP BY g.target, g.signal, g.suggested_change, g.confidence, g.task_class
                 ORDER BY link_count DESC, g.confidence DESC
                 LIMIT ?
            """, (task_class, limit * 4 if strip_framework else limit)).fetchall()
        except sqlite3.OperationalError:
            linked = []
        try:
            # Recency window: an un-windowed GROUP BY ranks a hotspot from any
            # era by lifetime count, so a burst of `execute/dispatch_error`s from
            # 2026-07 never ages out and is injected as if it were current. Only
            # failures inside the window are a live hotspot; MO_HOTSPOT_WINDOW_DAYS
            # overrides the default 30-day window.
            try:
                _hotspot_days = int(os.environ.get("MO_HOTSPOT_WINDOW_DAYS", "30"))
            except (TypeError, ValueError):
                _hotspot_days = 30
            hotspot_cutoff = (
                datetime.datetime.now(datetime.timezone.utc)
                - datetime.timedelta(days=max(_hotspot_days, 0))
            ).strftime("%Y-%m-%dT%H:%M:%S")
            hotspots = con.execute("""
                SELECT fm.workflow_stage, fm.failure_category, COUNT(*) AS n,
                       MAX(fm.occurred_at) AS last_at,
                       (SELECT fm2.error_message FROM failure_memory fm2
                         WHERE fm2.workflow_stage = fm.workflow_stage
                           AND fm2.failure_category = fm.failure_category
                         ORDER BY fm2.occurred_at DESC LIMIT 1) AS last_error
                  FROM failure_memory fm
                 WHERE fm.occurred_at >= ?
                 GROUP BY fm.workflow_stage, fm.failure_category
                 ORDER BY n DESC, last_at DESC
                 LIMIT ?
            """, (hotspot_cutoff, limit)).fetchall()
        except sqlite3.OperationalError:
            hotspots = []
        try:
            blame = con.execute("""
                SELECT lane, code_region, task_class, severity, penalty,
                       decay_halflife_days, ts
                  FROM defect_attributions
                 WHERE task_class = ?
                 ORDER BY ts DESC
                 LIMIT ?
            """, (task_class, limit)).fetchall()
        except sqlite3.OperationalError:
            blame = []
    finally:
        con.close()
    return linked, hotspots, blame


def graph_context_md(task_class: str, limit: int = 5, db: str | None = None) -> str:
    """Failure-linked graph context block; '' when gated off, the DB is missing,
    or all three sub-sections are empty. Includes the same project-scope filter
    as failure_modes_md: framework-internal targets are stripped when MO_TARGET_CWD
    is set and differs from MINI_ORK_ROOT. Never raises, for any DB state."""
    if os.environ.get("MO_GRAPH_CONTEXT", "1") != "1":
        return ""
    dbp = _db_path(db)
    if not os.path.isfile(dbp):
        return ""
    strip_framework = False
    tgt, root = context_env("MO_TARGET_CWD", ""), context_env("MINI_ORK_ROOT", "")
    if tgt and root:
        try:
            strip_framework = os.path.realpath(tgt) != os.path.realpath(root)
        except OSError:
            strip_framework = False
    linked, hotspots, blame = _graph_context_rows(task_class, limit, dbp, strip_framework)
    if strip_framework:
        linked = [r for r in linked
                  if not r[0].startswith(FRAMEWORK_INTERNAL_PREFIXES)][:limit]
    else:
        linked = linked[:limit]

    now_utc = datetime.datetime.utcnow()
    blame_lines = []
    for lane, region, _task_class, severity, penalty, halflife, ts in blame:
        try:
            pen = float(penalty)
            hlf = float(halflife) if halflife is not None else 30.0
        except (TypeError, ValueError):
            continue
        if hlf <= 0:
            continue
        tsv = str(ts).strip().rstrip("Z").replace("T", " ")
        parsed = None
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
            try:
                parsed = datetime.datetime.strptime(tsv, fmt)
                break
            except ValueError:
                parsed = None
        if parsed is None:
            continue
        age_days = max((now_utc - parsed).total_seconds() / 86400.0, 0.0)
        decayed = pen * (0.5 ** (age_days / hlf))
        blame_lines.append(
            f"- [{lane}/{region}] severity={severity} decayed_penalty={decayed:.3f}")

    if not linked and not hotspots and not blame_lines:
        return ""
    out = ["--- Learned graph context (failure-linked) ---"]
    if linked:
        out.append("Gradient targets evidenced by real failures (INNER JOIN):")
        for target, signal, change, _confidence, target_class, link_count in linked:
            scope = (f" [class: {target_class}]"
                     if target_class and target_class != task_class else "")
            out.append(f"- [{target}]{scope} {link_count} failure link(s): "
                       f"{(signal or '').strip()}")
            out.append(f"  Suggested fix (not verified as applied): {(change or '').strip()}")
    if hotspots:
        out.append("Recurring failure hotspots:")
        for stage, category, n, last_at, last_error in hotspots:
            detail = (last_error or "").strip().replace("\n", " ")
            detail = f" — {detail[:200]}" if detail else ""
            out.append(f"- [{stage}/{category}] {n}x (last {last_at}){detail}")
    if blame_lines:
        out.append("Outstanding defect blame (decay-weighted):")
        out.extend(blame_lines)
    out.append("--- /learned graph context ---")
    return "\n".join(out)


def operator_steering_md(role: str, db: str | None = None) -> str:
    """Consume and render operator guidance targeted at one agent role."""
    from mini_ork.steering import operator_steering

    rows = operator_steering.fetch_for(
        context_env("MINI_ORK_RUN_ID", ""), role, db_path=db
    )
    if not rows:
        return ""
    out = [
        "--- Operator steering (injected supervisor guidance) ---",
        f"{len(rows)} message(s) targeted at this node. Treat as load-bearing:",
    ]
    for row in rows:
        severity = str(row.get("severity", "info")).upper()
        source = row.get("source") or "unknown"
        out.append(f"- [{severity}] (from {source}) {row.get('message', '')}")
    out.append("--- /operator steering ---")
    return "\n".join(out)


def _contextnest_query(task_brief_path: str) -> str:
    try:
        with open(task_brief_path, encoding="utf-8") as fh:
            raw = fh.read()
    except OSError:
        return ""
    try:
        data = json.loads(raw)
    except Exception:
        return raw[:512].strip()
    if not isinstance(data, dict):
        return raw[:512].strip()
    parts = [
        value.strip()
        for key in ("title", "objective", "description", "task_class")
        if isinstance((value := data.get(key)), str) and value.strip()
    ]
    return " ".join(parts)[:600] if parts else raw[:512].strip()


def _capsule_query(query: str) -> str:
    for raw_token in query.split()[:5]:
        token = raw_token.strip("`#*.,:;!?()[]{}\"'")
        if len(token) >= 4 and any(char.isalnum() for char in token):
            return token
    return ""


def contextnest_atoms_md(
    task_brief_path: str,
    limit: int = 5,
    *,
    client=None,
) -> str:
    """Render ContextNest capsule content, falling back to retrieved atoms."""
    if os.environ.get("MO_DISABLE_CN", "0") == "1" or not os.path.isfile(task_brief_path):
        return ""
    from mini_ork import cn_client

    client = client or cn_client
    if not client.available():
        return ""
    query = _contextnest_query(task_brief_path)
    if not query:
        return ""
    capsule = client.capsule(_capsule_query(query), "14d")
    try:
        min_chars = int(os.environ.get("CN_CAPSULE_MIN_CHARS", "100"))
    except ValueError:
        min_chars = 100
    if len(capsule) > min_chars and any(
        line.startswith("## ") for line in capsule.splitlines()
    ):
        text = (
            "--- ContextNest capsule (kind-ordered substrate digest) ---\n"
            f"{capsule}\n"
            "--- /ContextNest capsule ---\n"
        )
    else:
        text = client.render_atoms_md(client.retrieve(query, int(limit)), int(limit))
    # Persist exactly what the engine injected so the run's settle can credit
    # the atoms this prompt actually carried. Prefer the client's own hook
    # (embedders can override it); fall back to the module helper.
    persist = getattr(client, "persist_prefetch", None) or cn_client.persist_prefetch
    try:
        persist(text, "context")
    except Exception:  # noqa: BLE001
        # fallback-guard: allow: the atom cache is an optimisation; a failed
        # write must never break context assembly.
        pass
    return text


def contextnest_recent_sessions_md(
    task_brief_path: str,
    max_files: int = 3,
    *,
    client=None,
) -> str:
    """Render recent ContextNest sessions for file hints in a task brief."""
    if os.environ.get("MO_DISABLE_CN", "0") == "1" or not os.path.isfile(task_brief_path):
        return ""
    from mini_ork import cn_client

    client = client or cn_client
    if not client.available():
        return ""
    try:
        with open(task_brief_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return ""
    candidates: list[str] = []
    if isinstance(data, dict):
        for key in ("files", "paths", "relevant_files", "targets"):
            value = data.get(key)
            if not isinstance(value, list):
                continue
            for item in value:
                if isinstance(item, str):
                    candidates.append(item)
                elif isinstance(item, dict):
                    path = item.get("path") or item.get("file") or item.get("name")
                    if isinstance(path, str):
                        candidates.append(path)
    sections: list[str] = []
    for path in candidates[: int(max_files)]:
        try:
            payload = json.loads(client.sessions_by_file(path))
        except Exception:
            continue
        sessions = payload.get("sessions") or payload.get("hits") or []
        if not sessions:
            continue
        lines = [f"- File `{path}` recently touched in:"]
        for session in sessions[:3]:
            session_id = session.get("session_id") or session.get("id", "")
            timestamp = (session.get("last_seen") or session.get("ts") or "")[:10]
            title = (session.get("title") or session.get("intent") or "").strip()[:80]
            lines.append(f"  - {session_id[:8]} ({timestamp}) {title}")
        sections.extend(lines)
    if not sections:
        return ""
    return (
        "--- ContextNest: recent sessions for relevant files ---\n"
        + "\n".join(sections)
        + "\n--- /ContextNest: recent sessions ---\n"
    )


def active_state_md(task_class: str = "__any__", days: int = 30, db: str | None = None) -> str:
    """Render the native active-state index for prompt injection."""
    if os.environ.get("MO_DISABLE_ACTIVE_STATE", "0") == "1":
        return ""
    from mini_ork.orchestration.active_state_index import render_active_state_block

    return render_active_state_block(task_class, days, db_path=db)


def main(argv: list[str] | None = None) -> int:
    """CLI used by shell integration fixtures while their owners remain Bash."""
    parser = argparse.ArgumentParser(prog="python -m mini_ork.context_assembler")
    sub = parser.add_subparsers(dest="command", required=True)
    assemble = sub.add_parser("assemble")
    assemble.add_argument("task_brief_path")
    assemble.add_argument("workflow_node")
    atoms = sub.add_parser("contextnest-atoms")
    atoms.add_argument("task_brief_path")
    atoms.add_argument("limit", nargs="?", type=int, default=5)
    recent = sub.add_parser("contextnest-recent-sessions")
    recent.add_argument("task_brief_path")
    recent.add_argument("max_files", nargs="?", type=int, default=3)
    args = parser.parse_args(argv)
    if args.command == "assemble":
        print(json.dumps(context_assemble(args.task_brief_path, args.workflow_node)))
    elif args.command == "contextnest-atoms":
        sys.stdout.write(contextnest_atoms_md(args.task_brief_path, args.limit))
    else:
        sys.stdout.write(
            contextnest_recent_sessions_md(args.task_brief_path, args.max_files)
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
