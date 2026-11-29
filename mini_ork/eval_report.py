"""Release-readiness reporting for a recipe, read-only over ``state.db``.

``mini-ork eval-report <recipe>`` answers one question for a release decision:
*over the last N runs of this recipe, did we deliver, did the verifiers say
something, and what did it cost?* Everything it needs is already recorded per
run in ``state.db``; today answering that means writing SQL by hand.

This module is the pure core, split from the CLI so it can be imported and
tested without a process:

* :func:`collect` — one read-only pass over the tables, returning plain dicts.
* :func:`compute` — pure arithmetic over the collected rows, returning the
  report dict.
* :func:`load_gates` / :func:`load_tier` — YAML config, with ``ValueError`` on
  anything unknown.
* :func:`render_markdown` — the human report.
* :func:`compute_digest` / :func:`sign_report` / :func:`verify_report` — the
  tamper-evident envelope.

No model calls, no network, no writes. Every read goes through
:func:`mini_ork.sqlite_read.connect_readonly`, which leaves the database bytes
and mtime untouched; a table or column this database does not have becomes an
empty result plus a warning naming it, never a crash.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import json
import math
import sqlite3
import time
from collections import Counter, defaultdict
from pathlib import Path

from mini_ork import run_status
from mini_ork.sqlite_read import connect_readonly

__all__ = [
    "GATE_DEFAULTS",
    "ReportConfigError",
    "collect",
    "compute",
    "load_gates",
    "load_tier",
    "render_markdown",
    "compute_digest",
    "sign_report",
    "verify_report",
]

#: The release gates and their defaults, exactly as the kickoff pins them.
#: A ``None`` threshold means "not applied".
GATE_DEFAULTS = {
    "min_runs": 5,
    "min_delivery_rate": 0.8,
    "max_vacuous_rate": 0.05,
    "min_verifier_pass_rate": None,
    "max_p95_cost_usd": None,
    "max_p95_duration_s": None,
}

#: Statuses that count in the delivery denominator. ``not_needed`` and
#: ``superseded`` are terminal but were not attempts to deliver.
_CONSIDERED = frozenset({"published", "failed", "rolled_back"})

#: Per-run tables and the columns we read. Kept explicit so a missing column
#: fails loudly (and degrades) instead of a silent ``SELECT *`` mismatch.
_AUX_TABLES = {
    "execution_traces": ("status",),
    "verifier_results": (
        "verifier_name", "verdict", "is_false_positive", "is_false_negative"),
    "node_attempts": ("node_id", "node_type", "result", "failure_class",
                      "cost_usd"),
    "llm_calls": ("lane", "model_id", "cost_usd"),
}

_TIERS = frozenset({"simple", "secure"})


class ReportConfigError(Exception):
    """A secure-tier report cannot be produced from the current config.

    Raised before anything is written, so a misconfigured secure run leaves no
    half-signed report behind.
    """


# ─────────────────────────────────────────────────────────────────────────────
# Collection — the only I/O
# ─────────────────────────────────────────────────────────────────────────────

def _iso_utc(epoch) -> str:
    return (_dt.datetime.fromtimestamp(int(epoch), _dt.timezone.utc)
            .isoformat().replace("+00:00", "Z"))


def _fetch_children(con, table, columns, run_ids, warnings) -> dict:
    """Rows of ``table`` for ``run_ids``, grouped by run id.

    A missing table (or column) is not fatal: the kickoff requires an older
    database to still produce a report, with a warning naming the table.
    """
    if not run_ids:
        return {}
    placeholders = ",".join("?" for _ in run_ids)
    selected = ", ".join(columns)
    sql = (f"SELECT run_id, {selected} FROM {table} "
           f"WHERE run_id IN ({placeholders})")
    try:
        cursor = con.execute(sql, list(run_ids))
        rows = cursor.fetchall()
    except sqlite3.Error as exc:
        warnings.append(f"{table} unavailable (treating as no rows): {exc}")
        return {}
    grouped: dict = defaultdict(list)
    for row in rows:
        grouped[row[0]].append({col: row[i + 1] for i, col in enumerate(columns)})
    return dict(grouped)


def collect(db_path, recipe, *, since_days=30, last=None, now=None) -> dict:
    """Read the recipe's terminal runs in the window and their per-run rows.

    Returns only plain dicts/lists (no SQLite connection or row objects). A
    missing database raises ``FileNotFoundError`` from ``connect_readonly``; a
    missing table degrades to no rows plus a warning.
    """
    now = int(now if now is not None else time.time())
    since_days = int(since_days)
    since = now - since_days * 86400
    warnings: list[str] = []

    terminal = sorted(run_status.TERMINAL)
    placeholders = ",".join("?" for _ in terminal)
    sql = (
        "SELECT id, recipe, status, verdict, cost_usd, duration_ms, "
        "created_at, ended_at, artifact_hash FROM task_runs "
        f"WHERE recipe = ? AND status IN ({placeholders}) "
        "AND created_at >= ? ORDER BY created_at DESC"
    )

    connection = connect_readonly(db_path)
    try:
        try:
            cursor = connection.execute(sql, [recipe, *terminal, since])
            raw_rows = cursor.fetchall()
        except sqlite3.Error as exc:
            warnings.append(f"task_runs unavailable (treating as no rows): {exc}")
            raw_rows = []

        runs = [
            {
                "id": row[0],
                "recipe": row[1],
                "status": row[2],
                "verdict": row[3],
                "cost_usd": row[4],
                "duration_ms": row[5],
                "created_at": row[6],
                "ended_at": row[7],
                "artifact_hash": row[8],
            }
            for row in raw_rows
        ]
        if last is not None:
            runs = runs[: max(int(last), 0)]

        run_ids = [run["id"] for run in runs]
        children = {
            table: _fetch_children(connection, table, columns, run_ids,
                                   warnings)
            for table, columns in _AUX_TABLES.items()
        }
    finally:
        connection.close()

    return {
        "recipe": recipe,
        "now": now,
        "since_days": since_days,
        "last": last,
        "window": {
            "since_days": since_days,
            "last": last,
            "from": _iso_utc(since),
            "to": _iso_utc(now),
        },
        "runs": runs,
        "warnings": warnings,
        "execution_traces": children["execution_traces"],
        "verifier_results": children["verifier_results"],
        "node_attempts": children["node_attempts"],
        "llm_calls": children["llm_calls"],
    }


# ─────────────────────────────────────────────────────────────────────────────
# Computation — pure
# ─────────────────────────────────────────────────────────────────────────────

def _nearest_rank(values, percentile):
    """The value at 1-based rank ``ceil(p/100 * n)``, or ``None`` if empty."""
    if not values:
        return None
    ordered = sorted(values)
    rank = math.ceil(percentile / 100 * len(ordered))
    rank = max(1, min(rank, len(ordered)))
    return ordered[rank - 1]


def _per_run_cost(run, llm_rows) -> float:
    if llm_rows:
        return sum(float(call.get("cost_usd") or 0) for call in llm_rows)
    return float(run.get("cost_usd") or 0)


def _per_run_duration_s(run) -> float:
    duration_ms = run.get("duration_ms") or 0
    if duration_ms and duration_ms > 0:
        return float(duration_ms) / 1000.0
    ended_at = run.get("ended_at")
    if ended_at is not None and run.get("created_at") is not None:
        return ended_at - run["created_at"]
    return 0.0


def compute(collected, gates) -> dict:
    """Turn collected rows into the report dict (no I/O)."""
    runs = list(collected.get("runs") or [])
    warnings = list(collected.get("warnings") or [])
    gates = {**GATE_DEFAULTS, **dict(gates or {})}
    counts: dict = {}
    for run in runs:
        status = run.get("status")
        counts[status] = counts.get(status, 0) + 1
    considered = [run for run in runs if run.get("status") in _CONSIDERED]
    considered_ids = {run["id"] for run in considered}
    n_considered = len(considered)
    counts["considered"] = n_considered
    counts["total"] = len(runs)

    published = sum(1 for run in considered if run.get("status") == "published")
    delivery_rate = published / n_considered if n_considered else None

    traces = collected.get("execution_traces") or {}
    verifiers = collected.get("verifier_results") or {}
    nodes = collected.get("node_attempts") or {}
    calls = collected.get("llm_calls") or {}

    # A considered run is "vacuous" once, no matter how many vacuous rows it has.
    vacuous_ids = set()
    pass_n = fail_n = false_positives = false_negatives = 0
    for run_id in considered_ids:
        if any(row.get("status") == "vacuous" for row in traces.get(run_id, ())):
            vacuous_ids.add(run_id)
        for row in verifiers.get(run_id, ()):
            verdict = row.get("verdict")
            if verdict == "vacuous":
                vacuous_ids.add(run_id)
            elif verdict == "pass":
                pass_n += 1
            elif verdict == "fail":
                fail_n += 1
            false_positives += int(row.get("is_false_positive") or 0)
            false_negatives += int(row.get("is_false_negative") or 0)
    vacuous_rate = len(vacuous_ids) / n_considered if n_considered else None
    verifier_total = pass_n + fail_n
    verifier_pass_rate = pass_n / verifier_total if verifier_total else None

    reviewer_verdicts: dict = {}
    for run in runs:
        key = run.get("verdict") or "none"
        reviewer_verdicts[key] = reviewer_verdicts.get(key, 0) + 1

    run_costs = [_per_run_cost(run, calls.get(run["id"])) for run in runs]
    run_durations = [_per_run_duration_s(run) for run in runs]

    failing_nodes = _failing_nodes(nodes)
    lanes = _lanes(calls)
    run_entries = [
        {
            "id": run["id"],
            "status": run.get("status"),
            "verdict": run.get("verdict"),
            "cost_usd": cost,
            "duration_s": duration,
        }
        for run, cost, duration in zip(runs, run_costs, run_durations)
    ]

    metrics = {
        "delivery_rate": delivery_rate,
        "vacuous_rate": vacuous_rate,
        "verifier_pass_rate": verifier_pass_rate,
        "false_positives": false_positives,
        "false_negatives": false_negatives,
        "reviewer_verdicts": reviewer_verdicts,
        "cost_total_usd": sum(run_costs) if run_costs else 0.0,
        "cost_p50_usd": _nearest_rank(run_costs, 50),
        "cost_p95_usd": _nearest_rank(run_costs, 95),
        "duration_p50_s": _nearest_rank(run_durations, 50),
        "duration_p95_s": _nearest_rank(run_durations, 95),
    }

    verdict, failed_gates = _verdict(n_considered, metrics, gates)
    return {
        "recipe": collected.get("recipe"),
        "window": collected.get("window"),
        "counts": counts,
        "metrics": metrics,
        "gates": gates,
        "verdict": verdict,
        "failed_gates": failed_gates,
        "failing_nodes": failing_nodes,
        "lanes": lanes,
        "runs": run_entries,
        "warnings": warnings,
    }


def _failing_nodes(nodes) -> list:
    counts: Counter = Counter()
    classes: dict = defaultdict(Counter)
    for rows in nodes.values():
        for row in rows:
            if row.get("result") != "failure":
                continue
            node_id = row.get("node_id")
            counts[node_id] += 1
            classes[node_id][row.get("failure_class")] += 1
    ordered = sorted(counts.items(), key=lambda item: (-item[1], str(item[0])))
    out = []
    for node_id, count in ordered[:5]:
        dominant = classes[node_id].most_common(1)[0][0]
        out.append({
            "node_id": node_id,
            "count": count,
            "failure_class": dominant,
        })
    return out


def _lanes(calls) -> list:
    calls_by_lane: Counter = Counter()
    cost_by_lane: dict = defaultdict(float)
    for rows in calls.values():
        for row in rows:
            lane = row.get("lane") or "unknown"
            calls_by_lane[lane] += 1
            cost_by_lane[lane] += float(row.get("cost_usd") or 0)
    lanes = [
        {"lane": lane, "calls": calls_by_lane[lane],
         "cost_usd": cost_by_lane[lane]}
        for lane in calls_by_lane
    ]
    lanes.sort(key=lambda entry: (-entry["cost_usd"], str(entry["lane"])))
    return lanes


def _verdict(n_considered, metrics, gates):
    if n_considered < gates["min_runs"]:
        return "INSUFFICIENT_DATA", []

    failed = []

    def _fail(gate, threshold, actual):
        failed.append({"gate": gate, "threshold": threshold,
                       "actual": actual})

    checks = (
        ("min_delivery_rate", "delivery_rate", "min"),
        ("max_vacuous_rate", "vacuous_rate", "max"),
        ("min_verifier_pass_rate", "verifier_pass_rate", "min"),
        ("max_p95_cost_usd", "cost_p95_usd", "max"),
        ("max_p95_duration_s", "duration_p95_s", "max"),
    )
    for gate, metric_name, direction in checks:
        threshold = gates.get(gate)
        if threshold is None:
            continue
        actual = metrics.get(metric_name)
        # An applied gate with no value to compare cannot be shown to pass.
        if actual is None:
            _fail(gate, threshold, actual)
        elif direction == "max" and actual > threshold:
            _fail(gate, threshold, actual)
        elif direction == "min" and actual < threshold:
            _fail(gate, threshold, actual)

    return ("NOT_READY" if failed else "READY"), failed


# ─────────────────────────────────────────────────────────────────────────────
# Gates / tier config
# ─────────────────────────────────────────────────────────────────────────────

def _load_yaml(path):
    import yaml  # local import: keep the module's cold import light

    try:
        document = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    if document is None:
        return {}
    if not isinstance(document, dict):
        raise ValueError(f"{path}: expected a mapping at the top level")
    return document


def load_gates(home, path=None) -> dict:
    """Merge YAML gates over the defaults.

    ``path`` wins when given; otherwise ``<home>/config/release-gates.yaml`` is
    used when present. An unknown key raises ``ValueError`` naming it — a
    typo'd gate that silently does nothing is worse than a refused run.
    """
    gates = dict(GATE_DEFAULTS)
    target = Path(path) if path else Path(home) / "config" / "release-gates.yaml"
    if not Path(target).is_file():
        return gates
    document = _load_yaml(target)
    for key, value in document.items():
        if key not in GATE_DEFAULTS:
            raise ValueError(
                f"unknown release gate {key!r} in {target}; known gates: "
                + ", ".join(sorted(GATE_DEFAULTS)))
        gates[key] = value
    return gates


def load_tier(home) -> str:
    """Return ``simple`` or ``secure`` from ``<home>/config/eval-report.yaml``."""
    target = Path(home) / "config" / "eval-report.yaml"
    if not target.is_file():
        return "simple"
    document = _load_yaml(target)
    tier = document.get("tier", "simple")
    if tier not in _TIERS:
        raise ValueError(
            f"unknown eval-report tier {tier!r} in {target}; expected "
            "'simple' or 'secure'")
    return tier


# ─────────────────────────────────────────────────────────────────────────────
# Digest / signature / redaction
# ─────────────────────────────────────────────────────────────────────────────

def _canonical_json(report) -> str:
    payload = {k: v for k, v in report.items()
               if k not in ("digest", "signature")}
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def compute_digest(report) -> str:
    """SHA-256 hex over the canonical JSON, excluding ``digest``/``signature``."""
    return hashlib.sha256(_canonical_json(report).encode("utf-8")).hexdigest()


def sign_report(report, key: str) -> str:
    """HMAC-SHA256 hex over the same canonical JSON as :func:`compute_digest`."""
    return hmac.new(key.encode("utf-8"),
                    _canonical_json(report).encode("utf-8"),
                    hashlib.sha256).hexdigest()


def _vault_env():
    """The seam tests monkeypatch; the real chain resolves via the vault."""
    from mini_ork.dispatch.vault import vault_environment

    return vault_environment()


def _signing_key(*, require_protected: bool = True) -> str:
    env = _vault_env()
    if require_protected:
        gap = env.protection_gap() if hasattr(env, "protection_gap") else None
        if gap is not None:
            raise ReportConfigError(
                "MO_REPORT_SIGNING_KEY: the secure tier refuses to sign while "
                f"the secret chain is unprotected — {gap}")
    key = env.get("MO_REPORT_SIGNING_KEY") if hasattr(env, "get") else None
    if not key:
        raise ReportConfigError(
            "MO_REPORT_SIGNING_KEY is required for the secure tier; set it in "
            "the vault config or the environment")
    return key


def redact_report(report, home):
    """Recursively replace home/user paths in every string value."""
    home_text = str(Path(home))
    home_resolved = str(Path(home).resolve())
    user_home = str(Path.home())

    def _redact(value):
        if isinstance(value, str):
            text = value.replace(home_resolved, "<home>")
            if home_text != home_resolved:
                text = text.replace(home_text, "<home>")
            return text.replace(user_home, "~")
        if isinstance(value, list):
            return [_redact(item) for item in value]
        if isinstance(value, dict):
            return {key: _redact(item) for key, item in value.items()}
        return value

    return _redact(report)


def verify_report(home, report_dict) -> bool:
    """True when ``report_dict``'s digest (and signature, when secure) match."""
    if not isinstance(report_dict, dict):
        return False
    digest = report_dict.get("digest") or ""
    try:
        expected_digest = compute_digest(report_dict)
    except (TypeError, ValueError):
        return False
    if not hmac.compare_digest(expected_digest, str(digest)):
        return False

    if report_dict.get("tier") == "secure":
        signature = report_dict.get("signature") or ""
        try:
            key = _signing_key(require_protected=False)
        except ReportConfigError:
            return False
        expected_signature = sign_report(report_dict, key)
        if not hmac.compare_digest(expected_signature, str(signature)):
            return False
    return True


# ─────────────────────────────────────────────────────────────────────────────
# Rendering
# ─────────────────────────────────────────────────────────────────────────────

def _fmt_number(value, digits=4) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return str(value)
    return f"{value:.{digits}f}"


def _fmt_verdict_counts(counts) -> str:
    return ", ".join(f"{key}={count}" for key, count in sorted(counts.items()))


def render_markdown(report) -> str:
    """The human report: title, verdict, metrics, nodes, lanes, runs, warnings."""
    recipe = report.get("recipe")
    window = report.get("window") or {}
    lines = [f"# eval-report — {recipe}"]
    window_bits = []
    if window.get("since_days") is not None:
        window_bits.append(f"last {window['since_days']} days")
    if window.get("last") is not None:
        window_bits.append(f"most recent {window['last']} runs")
    if window.get("from") and window.get("to"):
        window_bits.append(f"{window['from']} → {window['to']}")
    if window_bits:
        lines.append("")
        lines.append("Window: " + "; ".join(window_bits))

    lines.append("")
    lines.append(f"**Verdict: {report.get('verdict')}**")
    failed_gates = report.get("failed_gates") or []
    if failed_gates:
        lines.append("")
        lines.append("Failed gates:")
        for gate in failed_gates:
            lines.append(
                f"- {gate['gate']}: actual {_fmt_number(gate.get('actual'))} "
                f"(threshold {_fmt_number(gate.get('threshold'))})")
    else:
        lines.append("")
        lines.append("Failed gates: none")

    metrics = report.get("metrics") or {}
    lines.append("")
    lines.append("## Metrics")
    lines.append("")
    lines.append("| Metric | Value |")
    lines.append("| --- | --- |")
    for name in ("delivery_rate", "vacuous_rate", "verifier_pass_rate",
                 "false_positives", "false_negatives", "cost_total_usd",
                 "cost_p50_usd", "cost_p95_usd", "duration_p50_s",
                 "duration_p95_s"):
        lines.append(f"| {name} | {_fmt_number(metrics.get(name))} |")
    reviewer = metrics.get("reviewer_verdicts") or {}
    lines.append(f"| reviewer_verdicts | {_fmt_verdict_counts(reviewer)} |")

    lines.append("")
    lines.append("## Failing nodes")
    lines.append("")
    failing_nodes = report.get("failing_nodes") or []
    if failing_nodes:
        lines.append("| Node | Failures | Dominant failure_class |")
        lines.append("| --- | --- | --- |")
        for node in failing_nodes:
            lines.append(f"| {node['node_id']} | {node['count']} | "
                         f"{node.get('failure_class')} |")
    else:
        lines.append("None.")

    lines.append("")
    lines.append("## Lane mix")
    lines.append("")
    lanes = report.get("lanes") or []
    if lanes:
        lines.append("| Lane | Calls | Cost (USD) |")
        lines.append("| --- | --- | --- |")
        for lane in lanes:
            lines.append(f"| {lane['lane']} | {lane['calls']} | "
                         f"{_fmt_number(lane['cost_usd'])} |")
    else:
        lines.append("None.")

    lines.append("")
    lines.append("## Runs")
    lines.append("")
    runs = report.get("runs") or []
    if runs:
        lines.append("| Run | Status | Verdict | Cost (USD) | Duration (s) |")
        lines.append("| --- | --- | --- | --- | --- |")
        for run in runs:
            lines.append(
                f"| {run['id']} | {run.get('status')} | "
                f"{run.get('verdict') or 'none'} | "
                f"{_fmt_number(run.get('cost_usd'))} | "
                f"{_fmt_number(run.get('duration_s'))} |")
    else:
        lines.append("None.")

    lines.append("")
    lines.append("## Warnings")
    lines.append("")
    warnings = report.get("warnings") or []
    if warnings:
        for warning in warnings:
            lines.append(f"- {warning}")
    else:
        lines.append("None.")

    return "\n".join(lines) + "\n"
