"""Canonical Python verifier dispatcher.

Strangler-fig parity port. Reads artifact_contract.success_verifiers[] from the
plan, runs each verifier script/command, evaluates the ported
``gate_registry.gate_run_all``, and computes the verdict
(pass|fail|partial|vacuous|dry-run) with the same minimum-evidence assertions as
bash. Verifier scripts are dispatched extension-natively (``.py`` → the current
interpreter, ``.sh`` → bash with a deprecation warning); the ported logic is the
resolution + verdict computation.

    main(argv=None, *, db=None, root=None) -> int   # 0 ok / 1 fail
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import uuid
from pathlib import Path

from mini_ork import trace_store
from mini_ork.context import context_env

from mini_ork.gates import gate_registry
from mini_ork.runtime.contract import run_check  # routing helper (kickoff §2)
from mini_ork.verify import knobs
from mini_ork.verify.levels import ABSTAIN_RC, abstain_kind

_USAGE = """Usage: mini-ork verify <artifact-path> [--plan <plan.json>] [--task-class <name>] [--dry-run]

Run artifact verifiers and gates. Emits JSON verdict on stdout.

Options:
  --plan <path>         Path to plan.json containing artifact_contract
  --task-class <name>   Override task class for gate selection
  --dry-run             List verifiers; do not execute them
  --help                Show this help
"""


def _rolled_back_paths(run_dir: str) -> set[str]:
    """Realpaths the run's rollback node reverted (``rolled-back.json``, written
    by ``execute_handlers._record_rolled_back``). Empty when rollback did not
    run or recorded nothing."""
    if not run_dir:
        return set()
    try:
        doc = json.load(open(os.path.join(run_dir, "rolled-back.json"), encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    paths = doc.get("paths") if isinstance(doc, dict) else None
    return {os.path.realpath(str(p)) for p in paths or []}


def _resolve_home_db(db):
    home = os.environ.get("MINI_ORK_HOME") or os.path.join(os.getcwd(), ".mini-ork")
    db = db or os.environ.get("MINI_ORK_DB") or os.path.join(home, "state.db")
    return home, db


def _newest_plan(home):
    newest = None
    runs = os.path.join(home, "runs")
    if os.path.isdir(runs):
        for p in Path(runs).rglob("plan.json"):
            if newest is None or p.stat().st_mtime > Path(newest).stat().st_mtime:
                newest = str(p)
    return newest or ""


def _verifier_stem(raw):
    stem = raw[len("verifiers/"):] if raw.startswith("verifiers/") else raw
    return stem[:-3] if stem.endswith((".sh", ".py")) else stem


def _dag_result(run_dir, name):
    """The workflow verifier node's persisted result for ``name``, or ``None``.

    The verifier node writes ``<run_dir>/verifier_<stem>.json`` (see
    ``execute_handlers._handle_verifier``), where ``<stem>`` is computed by the
    exact same ``_verifier_stem`` rule used here. The file is a byte copy of the
    verifier's evidence log, so a real one usually carries log lines ahead of the
    JSON payload; parse it the way the other in-tree readers do
    (``scheduler._load_verifier``): whole-file ``json.loads`` first, then the last
    line that parses as a JSON object. Only a dict carrying a ``pass`` key is a
    reusable result — a missing file, a parse error or a non-dict returns
    ``None`` so the caller runs the script unchanged.

    A reusable result must satisfy the same minimum-evidence assertion as a
    fresh verifier: its ``evidence_path`` file exists and is non-empty, or the
    JSON carries an ``error_summary``. Otherwise it is treated as missing and
    the caller falls back to running the script.
    """
    if not run_dir:
        return None
    path = os.path.join(run_dir, f"verifier_{_verifier_stem(name)}.json")
    try:
        text = open(path, encoding="utf-8", errors="replace").read()
    except OSError:
        return None
    payload = None
    try:
        loaded = json.loads(text)
    except ValueError:
        loaded = None
    if isinstance(loaded, dict) and "pass" in loaded:
        payload = loaded
    else:
        # Log-line-prefixed (or multi-object) file: the result is the last line
        # that parses as a JSON object with a ``pass`` key — the same bottom-up
        # scan ``_declared_unmeasured`` uses below.
        for line in reversed(text.splitlines()):
            line = line.strip()
            if not (line.startswith("{") and line.endswith("}")):
                continue
            try:
                cand = json.loads(line)
            except ValueError:
                continue
            if isinstance(cand, dict) and "pass" in cand:
                payload = cand
                break
    if not isinstance(payload, dict) or "pass" not in payload:
        return None
    # Minimum evidence: a reused result certifies only when its evidence file
    # exists and is non-empty, or it carries an error_summary. ``evidence_path``
    # may be null (the "no test runner detected — skipped" shape), so coerce
    # before touching the filesystem.
    ev_path = str(payload.get("evidence_path") or "")
    evidence_ok = bool(ev_path) and os.path.isfile(ev_path) and os.path.getsize(ev_path) > 0
    if not (evidence_ok or payload.get("error_summary")):
        return None
    return payload


def _read_run_profile(run_dir):
    """The run's own ``run_profile.json``, or {} when it has none."""
    if not run_dir:
        return {}
    try:
        with open(os.path.join(run_dir, "run_profile.json"), encoding="utf-8") as handle:
            profile = json.load(handle)
    except (OSError, ValueError):
        return {}
    return profile if isinstance(profile, dict) else {}


def _recipe_bases(profile, root, home):
    """Every root a run's recipe may live under, most specific first.

    The run's own home comes first: a local recipe overlay lives in
    ``$MINI_ORK_HOME/recipes/`` and is what a run resolves ahead of the engine's
    copy. Then the engine that dispatched the run (a worktree or the primary
    checkout), then ``MINI_ORK_RECIPE_ROOT`` for a caller verifying against a
    tree other than the one it is running from, then the caller's root and home.

    The profile's record wins over the caller's environment for the same reason
    its recipe does: it describes the run being verified, not this process.
    """
    roots = profile.get("roots")
    roots = roots if isinstance(roots, dict) else {}
    out: list[str] = []
    for base in (str(roots.get("home") or ""), str(roots.get("engine") or ""),
                 os.environ.get("MINI_ORK_RECIPE_ROOT", ""), root or "", home or ""):
        if base and base not in out:
            out.append(base)
    return out


def _find_verifier_script(raw, root, home, run_dir=""):
    stem = _verifier_stem(raw)
    # Prefer the extension the contract named; fall back to the sibling so a
    # .sh reference still resolves after a recipe ports its verifier to .py
    # (and vice versa for not-yet-repointed contracts).
    exts = [".py", ".sh"] if raw.endswith(".py") else [".sh", ".py"]
    profile = _read_run_profile(run_dir)
    # The run's own record names the recipe. An ambient MINI_ORK_RECIPE belongs
    # to whatever launched this process and is absent when a verifier is
    # re-run by hand against a finished run — which is exactly when the recipe
    # scripts have to be found without it.
    recipe = str(profile.get("recipe") or os.environ.get("MINI_ORK_RECIPE") or "").strip()
    bases = ([os.path.join(base, "recipes", recipe, "verifiers")
              for base in _recipe_bases(profile, root, home)] if recipe else [])
    # Recipe-less global verifiers live directly under a home or root.
    bases += [os.path.join(base, "verifiers")
              for base in (home, root) if base]
    for ext in exts:
        for base in bases:
            cand = os.path.join(base, f"{stem}{ext}")
            if os.path.isfile(cand):
                return cand
    return ""


def _node_id_for_script(workflow_path, script, run_dir):
    """The workflow node whose ``verifier_ref`` is ``script``, or "".

    ``workflow.nodes`` is authoritative only when it names one node. Several
    nodes may share one script (``author-style-imitation-review`` runs
    ``verifiers/search_batch.py`` in five), so an ambiguous match is narrowed
    by the run's evidence: exactly one of the candidates has the input manifest
    this function's caller requires. If two did, the answer is still unknown and
    this returns "" instead of guessing whose inputs a verifier should read.
    """
    try:
        from mini_ork.workflow import compile_workflow
        workflow = compile_workflow(workflow_path)
    except Exception:  # noqa: BLE001 — an uncompilable recipe is "no boundary", not a crash
        return ""
    recipe_dir = os.path.dirname(os.path.abspath(workflow_path))
    target = os.path.realpath(script)
    target_name = os.path.basename(target)
    # The profile's recipe may live in a different checkout than the script
    # being dispatched (a run dispatched by a worktree, verified from the
    # home), so a path equality alone would miss. Same file name under a
    # same-named directory (``verifiers/``) is the same declared verifier.
    script_dir_name = os.path.basename(os.path.dirname(target))

    def _names_this_script(ref):
        ref_path = os.path.realpath(os.path.join(recipe_dir, ref))
        if ref_path == target:
            return True
        return (os.path.basename(ref_path) == target_name
                and os.path.basename(os.path.dirname(ref_path)) == script_dir_name)

    matches = [
        name for name, node in workflow.nodes.items()
        if node.verifier_ref and _names_this_script(node.verifier_ref)
    ]
    if len(matches) == 1:
        return matches[0]
    materialized = [
        name for name in matches
        if os.path.isfile(os.path.join(
            run_dir, "workspace", "manifests", f"{name}.inputs.json"))
    ]
    return materialized[0] if len(materialized) == 1 else ""


def _node_input_env(root, run_dir, script, home=""):
    """The artifact boundary ``execute`` published, recovered for a re-run.

    ``mini-ork verify`` re-runs recipe verifiers (after a rollback, or with
    ``MO_VERIFY_RERUN=1``). ``execute`` publishes
    ``MINI_ORK_NODE_INPUT_DIR``/``..._MANIFEST`` for every node whose inputs
    the artifact ledger materialized; this dispatcher used to set only
    ``ARTIFACT_PATH``, so a verifier that reads its staged inputs
    (``recipes/*/verifiers/_stage.py`` and this repo's
    ``frontier-llm-research`` scripts) either raised KeyError or, with the
    ``.get(…, "")`` fallback, read an empty directory and judged nothing.

    The boundary is already on disk — ``execute`` wrote
    ``<run_dir>/workspace/inputs/<node>/`` and
    ``<run_dir>/workspace/manifests/<node>.inputs.json`` — so recover it
    rather than re-materializing: no artifact is rewritten and the verifier
    reads exactly the copy the run was judged on.

    Returns {} when the run has no recipe profile, the workflow does not
    compile, no single node names this script, or the manifest is missing.
    Empty is not an error here: the verifier keeps its own fail-closed
    behaviour and names what it could not find.
    """
    if not run_dir or not script:
        return {}
    profile = _read_run_profile(run_dir)
    if not profile:
        return {}
    # The profile is the run's own record; an ambient MINI_ORK_RECIPE belongs
    # to whatever launched this process and must not rename the run's recipe.
    recipe = str(profile.get("recipe") or os.environ.get("MINI_ORK_RECIPE") or "").strip()
    if not recipe:
        return {}
    # The workflow is whichever copy of this recipe the run itself would have
    # read: an overlay in the run's own home outranks the engine's copy, and
    # the node ids that boundary binds to are that file's, not a lookalike's.
    workflow_path = ""
    for base in _recipe_bases(profile, root, home):
        candidate = os.path.join(base, "recipes", recipe, "workflow.yaml")
        if os.path.isfile(candidate):
            workflow_path = candidate
            break
    if not workflow_path:
        return {}
    node_id = _node_id_for_script(workflow_path, script, run_dir)
    if not node_id:
        return {}
    manifest = os.path.join(run_dir, "workspace", "manifests", f"{node_id}.inputs.json")
    if not os.path.isfile(manifest):
        return {}
    return {
        "MINI_ORK_NODE_INPUT_DIR": os.path.join(run_dir, "workspace", "inputs", node_id),
        "MINI_ORK_NODE_INPUT_MANIFEST": manifest,
    }


def _script_env(artifact_path, boundary):
    """The environment for a script-branch verifier.

    ``ARTIFACT_PATH`` is the legacy contract every verifier may read. The
    node-input pair is carried only when this run's boundary was recovered: a
    value already in the environment belongs to the node that invoked
    ``verify`` (a verifier re-run from inside a node inherits that node's
    inputs), so an unrecovered boundary must CLEAR it rather than let the
    verifier judge someone else's artifacts.
    """
    env = {**os.environ, "ARTIFACT_PATH": artifact_path}
    for key in ("MINI_ORK_NODE_INPUT_DIR", "MINI_ORK_NODE_INPUT_MANIFEST"):
        value = boundary.get(key)
        if value:
            env[key] = value
        else:
            env.pop(key, None)
    return env


def _reads_input_dir(script) -> bool:
    """Whether the verifier's own text reads the node-input boundary.

    The recovery warning is only honest for a script that would have used the
    variable; most non-recipe verifiers never mention it (or import the
    recipe's ``_inputs`` helper), and an empty boundary is their correct state.
    """
    try:
        with open(script, encoding="utf-8", errors="replace") as handle:
            text = handle.read(65536)
    except OSError:
        return False
    return any(marker in text for marker in
               ("MINI_ORK_NODE_INPUT_DIR", "_inputs import", "input_dir(",
                # The other helper shape: a thin wrapper calling into the
                # recipe's ``_stage`` module, which reads the boundary itself.
                "from _stage import", "import _stage"))


def _verifier_argv(script):
    """Extension-native verifier dispatch: ``.py`` runs under the current
    interpreter; ``.sh`` keeps working via bash (user-facing contract) with a
    one-line deprecation warning; anything else keeps legacy bash behavior."""
    if script.endswith(".py"):
        return [sys.executable, script]
    if script.endswith(".sh"):
        sys.stderr.write(
            f"warning: verifier '{script}' is a bash script — .sh verifiers are deprecated, port to .py\n")
    return ["bash", script]


def _evidence_tail(evidence) -> str:
    """Last non-empty line of verifier output, capped at 200 chars.

    Failure results carry this inline so run logs and the why-viewer surface
    the actual breakage (rc + stderr tail) without opening the evidence file.
    """
    try:
        text = (evidence or b"").decode("utf-8", "replace")
    except AttributeError:
        text = str(evidence or "")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return lines[-1][:200] if lines else ""


def _evidence_stem(raw):
    stem = _verifier_stem(raw)
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem.strip()).strip("._-")
    return stem[:120] or "verifier"


def _find_verifier_command(raw, plan_path):
    if not plan_path or not os.path.isfile(plan_path):
        return ""
    try:
        plan = json.load(open(plan_path, encoding="utf-8"))
    except Exception:
        return ""
    checks = plan.get("verifier_contract", {}).get("checks", [])
    if not isinstance(checks, list):
        return ""
    raw_clean = raw.strip()
    for check in checks:
        if not isinstance(check, dict):
            continue
        command = str(check.get("command") or "").strip()
        if not command:
            continue
        candidates = {str(check.get("id") or "").strip(), str(check.get("description") or "").strip(),
                      command, f"{command} exits 0",
                      f"{command} prints valid JSON containing goal, confidence, nodes, and learningSignals"}
        if (raw_clean in candidates or raw_clean.startswith(f"{command} exits 0 ")
                or raw_clean.startswith(f"{command} prints ")):
            return command
    return ""


def _declared_unmeasured(evidence) -> str:
    """The note a verifier gave when it declared that it measured nothing, or ``""``.

    Exit 0 with evidence is a pass, except when that evidence is the verifier
    saying it did not check anything: a ``{"verdict": "vacuous"}`` envelope (the
    metamorphic verifier with no spec) or an explicit ``"pass": null``. Counting
    that as a pass is the vacuous pass the zero-byte guard exists to stop, just
    with a few bytes of JSON in front of it. stderr is merged into the evidence,
    so the envelope is found as the last line that parses as a JSON object.
    """
    text = evidence.decode("utf-8", "replace") if isinstance(evidence, bytes) else str(evidence or "")
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not (line.startswith("{") and line.endswith("}")):
            continue
        try:
            env = json.loads(line)
        except ValueError:
            continue
        if not isinstance(env, dict):
            continue
        # A positive verdict wins over any abstention word. The canonical
        # node-level reader (execute.py's ``abstain_kind``) abstains only when
        # ``pass is not True``, and code-fix's ``fallback_guard.py`` emits
        # ``{"pass": true, "status": "unverified"}`` for a non-gating "not
        # checked" finding — reading that as unmeasured would withhold the
        # publish for every patch with no change surface to guard.
        if env.get("pass") is True:
            return ""
        # The canonical abstain contract (docs/architecture/verification-stack.md;
        # ``execute.py``'s node-level reader): the ENVELOPE decides, not the exit
        # code and not the ``pass`` bit. A verifier that says ``status:
        # unverified|abstain``, ``verdict: abstain|vacuous``, or declares an
        # ABSTAINING_KINDS ``failure_kind`` never judged the code — code-fix's
        # ``security.py`` emits exactly ``{"pass": false, "verdict": "abstain",
        # "status": "unverified", "failure_kind": "toolchain"}`` and exits 0.
        # Reading only ``verdict == "vacuous"`` and ``pass is None`` counted that
        # abstention as a pass, so a scanner that never installed greened the run.
        declared = str(env.get("status") or "").strip().lower()
        verdict = str(env.get("verdict") or "").strip().lower()
        if (verdict in ("vacuous", "abstain", "unverified")
                or declared in ("unverified", "abstain")
                or ("pass" in env and env["pass"] is None)
                or abstain_kind(env)):
            return str(env.get("note") or env.get("detail") or env.get("reason")
                       or f"verifier declared {verdict or declared or 'vacuous'}")
        return ""
    return ""


def _envelope_outcome(payload) -> str:
    """``"pass"`` / ``"fail"`` / ``"abstain"`` for one verifier payload dict.

    The same rule :func:`_declared_unmeasured` applies to raw evidence, used by
    the DAG-reuse branch so a cached result and a fresh run cannot disagree
    about the identical envelope. ``abstain`` covers every shape the canonical
    contract names (``status``/``verdict`` abstention, an ABSTAINING_KINDS
    ``failure_kind``, or an explicit ``pass: null``); any remaining non-True
    ``pass`` value — including a non-boolean such as the string "false" — is a
    refutation, because treating it as neither would fail open.
    """
    if not isinstance(payload, dict):
        return "fail"
    # Same precedence as :func:`_declared_unmeasured`: a positive verdict wins
    # (the node-level reader abstains only when ``pass is not True``), so a
    # non-gating ``{"pass": true, "status": "unverified"}`` is a pass.
    if payload.get("pass") is True:
        return "pass"
    status = str(payload.get("status") or "").strip().lower()
    verdict = str(payload.get("verdict") or "").strip().lower()
    if (status in ("unverified", "abstain")
            or verdict in ("vacuous", "abstain", "unverified")
            or abstain_kind(payload)):
        return "abstain"
    if "pass" in payload and payload["pass"] is None:
        return "abstain"
    return "fail"


def _unadmitted_verifier(script: str | None, root: str, name: str) -> str:
    """Why a *measured* verifier's PROVEN must not count, or ``""``.

    Instrument ⑩'s consumer: ``rank_verifiers`` drops a card whose sidecar kill
    score is below the floor, but nothing in a run ever asked it. The question
    that matters at verification time is narrower — should *this* verifier's
    green be trusted? A verifier that accepts every mutated expectation has a
    perfect pass record and no value, so its PROVEN is downgraded to unmeasured
    (neither pass nor fail), exactly like a declared-vacuous envelope.

    Unmeasured never blocks: no card, no sidecar, or a corrupt sidecar leaves
    the pass alone. Only a measured, below-floor score is refused.
    """
    if script is None:
        return ""
    card = os.path.join(os.path.dirname(script), f"{_verifier_stem(name)}.card.yaml")
    if not os.path.isfile(card):
        card = os.path.join(root or "", "verifiers", f"{_verifier_stem(name)}.card.yaml")
    if not os.path.isfile(card):
        return ""
    try:
        from mini_ork.gates import verifier_mutation
    except ImportError:
        return ""
    if not verifier_mutation.gate_enabled():
        return ""
    score = verifier_mutation.read_score(card)
    if verifier_mutation.admit(score):
        return ""
    return (
        f"verifier not admitted: mutation kill score {score:.2f} is below "
        f"{verifier_mutation.min_kill():.2f}"
    )


def _safe_trace_write(payload: dict, db: str) -> None:
    """Persist verifier telemetry without making observability a failure mode."""
    try:
        trace_store.trace_write(payload, db=db)
    except Exception:
        pass


def _parse_rows(results) -> list[dict]:
    """Verifier result rows as dicts; a row that does not parse keeps its text."""
    rows: list[dict] = []
    for raw in results or []:
        try:
            row = json.loads(raw)
        except (TypeError, ValueError):
            row = None
        rows.append(row if isinstance(row, dict) else {"raw": raw})
    return rows


def _record_post_run(*, trace_id: str, verdict: str, artifact_path: str,
                     task_class: str, pass_count: int, fail_count: int,
                     results, run_dir: str, db: str) -> None:
    """Persist the post-run verify result and flag a failure after publish.

    Observability only: a failure here must never change verify's verdict, its
    stdout or its exit code, so every step is contained. The result file is the
    run-local record of what the post-run verify measured; the flag escalates a
    run that was already marked ``published`` rather than staying silent about a
    failure discovered afterwards.
    """
    try:
        rows = _parse_rows(results)
        if run_dir and os.path.isdir(run_dir):
            record = {
                "trace_id": trace_id,
                "verdict": verdict,
                "artifact_path": artifact_path,
                "task_class": task_class,
                "pass_count": pass_count,
                "fail_count": fail_count,
                "results": rows,
                "written_at": int(time.time()),
            }
            try:
                with open(os.path.join(run_dir, "verify-result.json"), "w",
                          encoding="utf-8") as fh:
                    json.dump(record, fh, indent=2)
            except OSError:
                pass
        if verdict in ("fail", "partial"):
            try:
                from mini_ork.verify import post_publish_flag

                post_publish_flag.mark(
                    db,
                    os.environ.get("MINI_ORK_TASK_RUN_ID")
                    or context_env("MINI_ORK_RUN_ID", ""),
                    run_dir or "",
                    verdict,
                    trace_id=trace_id,
                    failing=[r for r in rows if r.get("pass") is False],
                    results_run_id=context_env("MINI_ORK_RUN_ID", ""),
                )
            except Exception:
                pass
    except Exception:
        pass


def _first_verifier_command(plan_path):
    """First command named in the plan's ``verifier_contract``, or ``""``."""
    if not plan_path or not os.path.isfile(plan_path):
        return ""
    try:
        checks = json.load(open(plan_path, encoding="utf-8")).get(
            "verifier_contract", {}).get("checks", [])
    except Exception:
        return ""
    if not isinstance(checks, list):
        return ""
    for check in checks:
        if isinstance(check, dict) and str(check.get("command") or "").strip():
            return str(check["command"]).strip()
    return ""


def _default_mutation_report(artifact_path):
    """Where the campaign writes its report and the gate later looks for it."""
    if not artifact_path:
        return ""
    return os.path.join(os.path.dirname(os.path.abspath(artifact_path)),
                        "mutation-validation.json")


def _run_mutation_campaign(artifact_path, plan_path):
    """Run the adversarial-mutation campaign so the mutation gate has evidence.

    SWE-ABS's move: mutate the candidate into plausible-but-wrong variants and
    check whether the suite still passes them. A variant that survives is a
    coverage gap — precisely what a green test run cannot tell you, and the
    failure mode this repo's extensional verifier is known to allow.

    Every input is resolved from the environment and the plan. A missing input
    means the campaign does not run, and the gate then reads the absence of a
    report as ``defer``: an unmeasured check is not a satisfied one. The
    workspace is never the mini-ork checkout unless it was named explicitly, so
    a campaign cannot mutate the framework that is running it.
    """
    if os.environ.get("MO_MUTATION_ADVERSARY", "1") == "0":
        return None
    workspace = (os.environ.get("MO_TARGET_CWD")
                 or os.environ.get("MINI_ORK_TARGET_REPO") or "")
    if not workspace or not os.path.isdir(workspace):
        return None
    test_cmd = os.environ.get("MO_MUTATION_TEST_CMD") or _first_verifier_command(plan_path)
    if not test_cmd:
        return None
    report_path = os.environ.get("MO_MUTATION_REPORT") or _default_mutation_report(artifact_path)
    if not report_path:
        return None
    log_path = os.environ.get("MO_MUTATION_LOG") or os.path.join(
        context_env("MINI_ORK_RUN_DIR", ""), "execute.log")
    try:
        from mini_ork.gates import mutation_adversary

        return mutation_adversary.run_campaign(
            workspace, test_cmd, log_path=log_path, report_path=report_path,
            max_mutations=mutation_adversary.max_mutations())
    except Exception:
        return None


def _write_verification_manifest(
    *, run_dir: str, task_class: str, artifact_path: str, verdict: str,
    plan_contract: dict, results: list[str],
) -> str:
    """Record which verification instruments could have run, and their status.

    The verdict payload is deliberately byte-stable (a knob-off run emits the
    same bytes as a knob-on run, so a disabled audit cannot be detected by
    diffing two payloads — that property is tested and wanted). This manifest
    is the other half of that trade: a separate, additive record written next
    to the level-vector stamp that says ``ran`` / ``skipped`` / ``shadow`` /
    ``not_applicable`` for every instrument the recipe could have used, and the
    knob that decided it.

    Nothing reads this file to make a decision. It exists so that "we could not
    measure this" stays distinguishable from "we measured it and it held" after
    the run is over, which is the property the target repo gets from making its
    policy text a versioned object (`dsh:src/app/prompts.ts:186`).

    Returns the path written, or "" when there is nothing to write.
    """
    if not run_dir or not os.path.isdir(run_dir):
        return ""

    verifier_text = " ".join(str(v) for v in (plan_contract.get("success_verifiers") or []))
    codefix_recipe = "code-fix" in verifier_text or task_class in ("code_fix", "codefix")

    instruments: list[dict] = []

    contract_source = (plan_contract.get("contract_source") or "").strip()
    if contract_source == "missing":
        instruments.append({
            "instrument": "artifact_contract",
            "status": "skipped",
            "knob": "",
            "detail": "recipe declares no artifact_contract.yaml; nothing asserted",
        })
    else:
        instruments.append({
            "instrument": "artifact_contract",
            "status": "ran",
            "knob": "",
            "detail": f"contract_source={contract_source or 'unknown'}",
        })

    adequacy = os.environ.get("MO_SUITE_ADEQUACY", "1")
    adequacy_on = knobs.flag("MO_SUITE_ADEQUACY", adequacy, True)
    instruments.append({
        "instrument": "suite_adequacy",
        "status": ("ran" if adequacy_on else "skipped") if codefix_recipe else "not_applicable",
        "knob": "" if adequacy_on else f"MO_SUITE_ADEQUACY={adequacy}",
        "detail": "" if codefix_recipe else "not a code-fix recipe",
    })

    certify = os.environ.get("MO_CODEFIX_CERTIFY", "shadow")
    instruments.append({
        "instrument": "certify_terms",
        "status": {"gate": "ran", "shadow": "shadow", "off": "skipped"}.get(certify, "shadow"),
        "knob": f"MO_CODEFIX_CERTIFY={certify}",
        "detail": "" if certify != "shadow" else "computed, never obeyed",
    })

    # Gates that deferred: named, so an unrun gate never reads as a held one.
    for raw in results:
        try:
            row = json.loads(raw)
        except Exception:
            continue
        if row.get("verifier") != "__gates_unmeasured__":
            continue
        for gate in str(row.get("detail", "")).split(":", 1)[-1].split(","):
            gate = gate.strip()
            if gate:
                instruments.append({
                    "instrument": f"gate:{gate}",
                    "status": "skipped",
                    "knob": "",
                    "detail": "gate registry returned defer",
                })

    payload = {
        "schema_version": 1,
        "task_class": task_class,
        "artifact_path": artifact_path,
        "verdict": verdict,
        "instruments": instruments,
    }
    path = os.path.join(run_dir, "verification_manifest.json")
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=False)
            fh.write("\n")
    except OSError:
        return ""
    return path


def main(argv: list[str] | None = None, *, db: str | None = None, root: str | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    root = root or os.environ.get("MINI_ORK_ROOT") or os.getcwd()
    artifact_path = ""
    plan_path = os.environ.get("MINI_ORK_PLAN_PATH", "")
    task_class = os.environ.get("MINI_ORK_TASK_CLASS", "")
    dry_run = 1 if os.environ.get("MINI_ORK_DRY_RUN") == "1" else 0

    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--help", "-h"):
            sys.stdout.write(_USAGE); return 0
        elif a == "--dry-run":
            dry_run = 1; i += 1
        elif a == "--plan":
            plan_path = argv[i + 1]; i += 2
        elif a == "--task-class":
            task_class = argv[i + 1]; i += 2
        elif a.startswith("-"):
            sys.stderr.write(f"Unknown flag: {a}. Try --help\n"); return 2
        else:
            if not artifact_path:
                artifact_path = a; i += 1
            else:
                sys.stderr.write(f"Unexpected argument: {a}\n"); return 2

    home, db = _resolve_home_db(db)
    if not plan_path:
        plan_path = _newest_plan(home)

    run_dir = context_env("MINI_ORK_RUN_DIR") or None
    evidence_dir = (os.path.join(run_dir, "evidence") if run_dir and os.path.isdir(run_dir)
                    else os.path.join(home, "runs", "evidence"))
    os.makedirs(evidence_dir, exist_ok=True)

    # Kickoff §3 — pin both post-run branches to the run's pinned target root
    # so a verifier that ``cd``'s into ``cwd`` lands on the actual project,
    # not on whatever cwd ``mini-ork run`` was launched from. Resolved BEFORE
    # any branch that depends on ``cwd`` so the legacy ``cwd=None`` fallback
    # only fires for run dirs that were never pinned.
    pinned_target = ""
    if run_dir:
        try:
            from mini_ork.runtime.run_roots import load_run_roots
            _roots = load_run_roots(run_dir)
            if _roots and getattr(_roots, "target", ""):
                pinned_target = _roots.target
        except Exception:
            pinned_target = ""

    verifier_names: list[str] = []
    if plan_path and os.path.isfile(plan_path):
        try:
            plan = json.load(open(plan_path, encoding="utf-8"))
        except Exception:
            plan = {}
        if not task_class:
            task_class = plan.get("task_class", "generic")
        ac = plan.get("artifact_contract", {})
        if isinstance(ac, dict):
            verifier_names = [v for v in (ac.get("success_verifiers") or []) if v]
    task_class = task_class or "generic"

    trace_id = f"tr-verify-{int(time.time())}-{os.getpid()}"
    if dry_run == 0:
        _safe_trace_write({
            "trace_id": trace_id,
            "task_class": task_class,
            "status": "running",
        }, db)

    results: list[str] = []
    pass_count = fail_count = 0
    # Rows that abstained (declared they measured nothing). Tracked apart from
    # both counters so "every declared verifier declined to judge" is
    # distinguishable from "no verifier was configured at all" at the exit code.
    abstained = 0

    for name in verifier_names:
        if not name:
            continue
        script = _find_verifier_script(name, root, home, run_dir or "")
        # Second-resolution names collided: two `mini-ork verify` calls in the same
        # second shared one log, so the earlier result's evidence_path pointed at the
        # later run's verdict. Keep the `<stem>-<epoch>` prefix, add a unique suffix.
        ev = os.path.join(
            evidence_dir,
            f"{_evidence_stem(name)}-{int(time.time())}-{os.getpid()}-{uuid.uuid4().hex[:8]}.log",
        )
        if dry_run == 1:
            sys.stdout.write(f"[dry-run] verifier: {name} → {script or 'NOT_FOUND'}\n")
            results.append(f'{{"verifier":"{name}","pass":null,"evidence_path":"dry-run"}}')
            continue
        # Post-run reuse: the workflow's verifier node already ran this verifier
        # and persisted its result to <run_dir>/verifier_<stem>.json. Re-running
        # it here duplicates the suite on an unchanged tree and — after a
        # rollback — re-runs it against the reverted tree, truncating the run's
        # only copy of the failure evidence. Reuse the DAG result unless a
        # re-run is explicitly forced. The reused row flows through the gates
        # and the verdict computation exactly like a fresh one.
        if os.environ.get("MO_VERIFY_RERUN") != "1":
            dag = _dag_result(run_dir, name)
            if dag is None and run_dir and os.path.isfile(
                    os.path.join(run_dir, "rolled-back.json")):
                # Kickoff: the workflow skipped this verifier and rollback then
                # reverted the tree, so there is nothing left to verify. Running
                # the script here would run the suite against the reverted tree
                # and truncate the run's only copy of the failure evidence. The
                # row abstains (``pass: null``), exactly like the unmeasured row
                # below — it counts as neither pass nor fail.
                sys.stderr.write(
                    f"[verify] {name}: not re-run on a rolled-back tree "
                    "(MO_VERIFY_RERUN=1 to force)\n")
                results.append(json.dumps({
                    "verifier": name, "pass": None, "evidence_path": "",
                    "reused": "skipped",
                    "detail": "not run: the workflow skipped this verifier and the run was rolled back",
                }, separators=(",", ":")))
                continue
            if dag is not None:
                sys.stderr.write(
                    f"[verify] {name}: reused DAG result (MO_VERIFY_RERUN=1 to re-run)\n")
                # The SAME three-way rule as a fresh run: the envelope decides,
                # not the ``pass`` bit. An abstention envelope (``status:
                # unverified`` / ``failure_kind: toolchain``, shipped with ``pass:
                # false``) used to fall into the ``pass is not None`` branch and
                # count as a refutation here while the fresh branch counted the
                # identical envelope as a pass — the verdict depended on whether
                # a cached verifier_<stem>.json existed, and the fail direction
                # rolled the tree back for a check nothing ran.
                outcome = _envelope_outcome(dag)
                if outcome == "pass":
                    pass_count += 1
                elif outcome == "fail":
                    # A non-boolean ``pass`` (e.g. the string "false") is still a
                    # refutation: testing ``is False`` would fail open.
                    fail_count += 1
                else:
                    abstained += 1
                # Fixed-shape row: never splice the payload's own keys into the
                # results. A real verifier payload carries a ``verdict`` key
                # (``{"verdict": "pass", ...}``, see the framework-edit
                # verifiers), and ``mini_ork.cli.main`` reads the LAST
                # ``"verdict":"…"`` match in verify's stdout as the run's verdict
                # — so a reused pass-shaped payload would report a failing run as
                # ``pass``. Only the fields the verdict computation and the run
                # log need are copied; the payload's ``error_summary`` rides along
                # as ``detail``, the key fresh failure rows use.
                row = {"verifier": name,
                       "pass": None if outcome == "abstain" else dag.get("pass"),
                       "evidence_path": dag.get("evidence_path"), "reused": "dag"}
                if outcome == "abstain":
                    row["detail"] = "unmeasured: " + _declared_unmeasured(
                        json.dumps(dag).encode("utf-8"))
                elif dag.get("error_summary"):
                    row["detail"] = dag["error_summary"]
                results.append(json.dumps(row, separators=(",", ":")))
                continue
        if not script:
            command = _find_verifier_command(name, plan_path)
            if not command:
                results.append(f'{{"verifier":"{name}","pass":false,"evidence_path":"script_not_found"}}')
                fail_count += 1
                continue
            # Kickoff §3 — pass pinned target as ``cwd`` so a remote
            # placement finds it via the run's PathMap and the local branch
            # runs in the project even when launched from another cwd.
            rc, evidence = run_check(
                ["bash", "-lc", command],
                cwd=pinned_target or "",
                env=None,
                evidence_path=ev,
                timeout=0,
            )
            if isinstance(evidence, str):
                evidence = evidence.encode("utf-8", "replace")
            if rc == 0 and not evidence:
                evidence = f"verifier command exited 0: {command}\n".encode()
            Path(ev).write_bytes(evidence)
            ok = rc == 0
            rc, out_tail = rc, _evidence_tail(evidence)
        else:
            # Kickoff §3 — pass pinned target on the script branch too.
            # ARTIFACT_PATH is forwarded via env so recipe verifiers find
            # their namespace; ``run_check`` preserves the legacy
            # ``subprocess.run(stdout=PIPE, stderr=STDOUT)`` shape on the
            # local branch byte-for-byte.
            boundary = _node_input_env(root, run_dir or "", script, home)
            # Warn only where the gap is real: the verifier reads
            # $MINI_ORK_NODE_INPUT_DIR, the run materialized node inputs (so
            # the recipe uses the boundary), yet none could be mapped to this
            # script. Every other verifier stays quiet.
            if (not boundary and run_dir and _reads_input_dir(script)
                    and os.path.isdir(
                        os.path.join(run_dir, "workspace", "manifests"))):
                sys.stderr.write(
                    f"[verify] {name}: no node-input boundary recovered; "
                    "the verifier reads $MINI_ORK_NODE_INPUT_DIR\n")
            rc, out = run_check(
                _verifier_argv(script),
                cwd=pinned_target,
                env=_script_env(artifact_path, boundary),
                evidence_path=ev,
                timeout=0,
            )
            r_stdout = out if isinstance(out, bytes) else (out.encode("utf-8", "replace") if out else b"")
            ok = rc == 0
            if ok and os.path.getsize(ev) == 0:  # vacuous: exit 0 but no evidence → fail
                ok = False
            rc, out_tail = rc, _evidence_tail(r_stdout)
        unmeasured_note = _declared_unmeasured(Path(ev).read_bytes()) if ok else ""
        if ok and not unmeasured_note:
            # A measured, non-discriminating verifier's PROVEN is not evidence.
            unmeasured_note = _unadmitted_verifier(script, root or "", name)
        if unmeasured_note:
            # Neither pass nor fail: recorded so "did not run" stays visible,
            # and kept out of both counts so it cannot lift the verdict.
            abstained += 1
            results.append(json.dumps({"verifier": name, "pass": None,
                                       "detail": f"unmeasured: {unmeasured_note}",
                                       "evidence_path": ev}))
        elif ok:
            results.append(f'{{"verifier":"{name}","pass":true,"evidence_path":"{ev}"}}'); pass_count += 1
        else:
            detail = json.dumps(out_tail or (f"exit {rc} with no output" if rc else "vacuous pass suppressed: exit 0 with empty evidence"))
            results.append(f'{{"verifier":"{name}","pass":false,"rc":{rc},"detail":{detail},"evidence_path":"{ev}"}}'); fail_count += 1

    # Required-artifact assertion retained from the pre-retirement contract. A recipe that
    # declares a concrete, run-local artifact but produces nothing (missing OR
    # zero-byte) must FAIL — not launder into pass/partial/vacuous. Only ABSOLUTE
    # env-expanded paths (e.g. `${MINI_ORK_RUN_DIR}/framework-edit.diff`) are
    # enforced; relative canonical outputs are publish-targets (exempt). A real,
    # non-empty artifact passes (the 36KB-synthesis false-negative case).
    artifact_fail = False
    # Hoisted so the verification manifest can report the contract even when the
    # plan never reached the assertion block below.
    ac_req: dict = {}
    # Paths the plan block below already asserted, and the set rollback reverted.
    # Both are consulted by the CLI-artifact check so one path never gets two
    # ``__artifact__`` rows, and a rollback deletion is never reported as a
    # path the caller typed wrong.
    asserted: set[str] = set()
    rolled_back = _rolled_back_paths(context_env("MINI_ORK_RUN_DIR", ""))
    if dry_run == 0 and plan_path and os.path.isfile(plan_path):
        try:
            ac_req = json.load(open(plan_path, encoding="utf-8")).get("artifact_contract", {})
        except Exception:
            ac_req = {}
        if isinstance(ac_req, dict):
            seen: set[str] = set()
            asserted = seen
            for key in ("required_artifacts", "outputs"):
                for raw in ac_req.get(key, []) or []:
                    p = os.path.expandvars(str(raw))
                    if not os.path.isabs(p) or p in seen:
                        continue
                    seen.add(p)
                    if os.path.isfile(p) and os.path.getsize(p) > 0:
                        results.append(f'{{"verifier":"__artifact__","pass":true,"evidence_path":"{p}"}}')
                        pass_count += 1
                    elif os.path.realpath(p) in rolled_back:
                        # Still a fail — a reverted run must not verify as pass — but
                        # attributed to the rollback that deleted it, not reported as
                        # an artifact the implementer never produced.
                        sys.stderr.write(f"  [fail] required artifact reverted by rollback: {p}\n")
                        results.append(f'{{"verifier":"__artifact__","pass":false,"detail":"rolled_back","evidence_path":"{p}"}}')
                        fail_count += 1
                        artifact_fail = True
                    else:
                        sys.stderr.write(f"  [fail] required artifact missing or empty: {p}\n")
                        results.append(f'{{"verifier":"__artifact__","pass":false,"evidence_path":"{p}"}}')
                        fail_count += 1
                        artifact_fail = True
            # A recipe with no contract asserts nothing about its artifact. That
            # is a `defer`, not a pass: an empty requirement set and a satisfied
            # requirement set currently look identical in the payload, and a
            # gate that can be skipped by deleting a file is not a gate.
            declared = (ac_req.get("outputs") or ac_req.get("required_artifacts")
                        or ac_req.get("success_verifiers"))
            if not declared:
                missing = ac_req.get("contract_source") == "missing"
                results.append(json.dumps({
                    "verifier": "__artifact_contract__",
                    "pass": None,
                    "detail": ("no artifact contract for this recipe"
                               if missing else "artifact contract declares no requirements"),
                    "evidence_path": "artifact_contract:defer",
                }, separators=(",", ":")))

    # The artifact named on the CLI was never touched: ``artifact_path`` was only
    # forwarded as ``$ARTIFACT_PATH`` and echoed back, so ``mini-ork verify
    # /tmp/does-not-exist.json`` got a green light from any verifier that does
    # not read it. Enforced for ABSOLUTE paths only — the same exemption the
    # plan's declared-artifact assertion makes — because a relative artifact is a
    # publish target resolved against the target repo, not the caller's cwd.
    if dry_run == 0 and artifact_path:
        cli_artifact = os.path.expandvars(artifact_path)
        # Skip when the plan's contract already asserted this exact path: the
        # evidence row (pass, missing, or rolled_back) is already recorded.
        if os.path.isabs(cli_artifact) and cli_artifact not in asserted:
            present = os.path.exists(cli_artifact)
            empty_file = (present and os.path.isfile(cli_artifact)
                          and os.path.getsize(cli_artifact) == 0)
            if not present or empty_file:
                if os.path.realpath(cli_artifact) in rolled_back:
                    detail = "rolled_back"
                    sys.stderr.write(
                        f"  [fail] artifact reverted by rollback: {cli_artifact}\n")
                else:
                    detail = ("artifact path is empty" if empty_file
                              else "artifact path does not exist")
                    sys.stderr.write(f"  [fail] {detail}: {cli_artifact}\n")
                results.append(json.dumps({
                    "verifier": "__artifact__", "pass": False,
                    "detail": detail, "evidence_path": cli_artifact,
                }, separators=(",", ":")))
                fail_count += 1
                artifact_fail = True

    gate_verdict = "pass"
    # Gates are evaluated exclusively through the native registry. Recipe
    # verifiers can still be external commands, but framework gates do not
    # depend on a shell implementation being present on disk.
    gates_available = hasattr(gate_registry, "gate_run_all")
    if dry_run == 0 and gates_available:
        # Run the adversarial campaign first, so the mutation gate below has a
        # measurement to read rather than an absent report. It resolves its own
        # inputs and quietly returns None when any is missing — an unrun check
        # is a `defer`, which is visible in the verdict, not a silent pass.
        _run_mutation_campaign(artifact_path, plan_path)
        # The mutation-adversary gate reads the campaign report written next to
        # the artifact above.
        mutation_report = (os.environ.get("MO_MUTATION_REPORT", "")
                           or _default_mutation_report(artifact_path))
        ctx = json.dumps({"task_class": task_class, "artifact_path": artifact_path,
                          "plan_path": plan_path or "", "panel_run_id": context_env("MINI_ORK_RUN_ID", ""),
                          "mutation_report": mutation_report,
                          "workspace": (os.environ.get("MO_TARGET_CWD")
                                        or os.environ.get("MINI_ORK_TARGET_REPO") or ""),
                          "run_dir": run_dir or "",
                          "cost_usd": 0.0})
        try:
            summary = gate_registry.gate_run_all(db, task_class, ctx, mini_ork_root=root)
            gate_failed = bool(summary.get("any_fail", True))
            unmeasured = [g.get("gate_id", "") for g in summary.get("gates", [])
                          if g.get("verdict") == "defer"]
            failed_gates = sorted(g.get("gate_id", "") for g in summary.get("gates", [])
                                  if g.get("verdict") == "fail")
        except Exception:
            # A broken registry must not red every run — but it must not read as
            # a pass either. The gates did not run, so the verdict degrades to
            # "unmeasured" (→ partial, never a clean pass) and the manifest gets
            # a skip marker. Otherwise a run whose gates could not be evaluated
            # at all is indistinguishable from one whose gates ran and held.
            gate_failed = False
            gate_verdict = "unmeasured"
            unmeasured = ["registry_error"]
            failed_gates = []
        if gate_failed:
            gate_verdict = "fail"; fail_count += 1
            if failed_gates:
                # Name the gates that failed, so the post-run reader can tell a
                # real gate failure from a verifier that broke on its own.
                results.append(json.dumps({
                    "verifier": "__gates__",
                    "pass": False,
                    "evidence_path": "gate_registry",
                    "detail": "gate(s) failed: " + ", ".join(failed_gates),
                }, separators=(",", ":")))
            else:
                results.append('{"verifier":"__gates__","pass":false,"evidence_path":"gate_registry"}')
        elif gate_verdict == "unmeasured":
            # Neither pass nor fail: the registry raised, so no gate was
            # evaluated at all. A null result is the honest record.
            results.append('{"verifier":"__gates__","pass":null,"evidence_path":"gate_registry"}')
        else:
            results.append('{"verifier":"__gates__","pass":true,"evidence_path":"gate_registry"}')
        if unmeasured:
            # Neither pass nor fail: the check did not run. Recorded so "we could
            # not measure this" is distinguishable from "we measured it and it
            # held" — otherwise an unrun gate and a satisfied one look identical.
            results.append(json.dumps({
                "verifier": "__gates_unmeasured__",
                "pass": None,
                "detail": "gate(s) did not run: " + ", ".join(sorted(unmeasured)),
                "evidence_path": "gate_registry:defer",
            }))

    if dry_run == 1:
        verdict = "dry-run"
    elif artifact_fail:
        # Missing/empty required artifact is a hard fail: outranks an otherwise
        # passing verifier set so a hollow run cannot resolve to "partial".
        verdict = "fail"
    elif pass_count == 0 and fail_count == 0:
        verdict = "vacuous"
    elif fail_count == 0 and gate_verdict == "pass":
        verdict = "pass"
    elif pass_count == 0:
        verdict = "fail"
    else:
        verdict = "partial"

    # A record of instruments that were switched off or never ran. Written before
    # the payload so it exists even when a later step fails; it never changes the
    # verdict (the payload's byte-stability invariant is tested separately).
    if dry_run == 0:
        _write_verification_manifest(
            run_dir=run_dir or "", task_class=task_class,
            artifact_path=artifact_path, verdict=verdict,
            plan_contract=ac_req, results=results,
        )

    output = (
        "{\n"
        f'  "verdict": "{verdict}",\n'
        f'  "artifact_path": "{artifact_path or ""}",\n'
        f'  "task_class": "{task_class}",\n'
        f'  "pass_count": {pass_count},\n'
        f'  "fail_count": {fail_count},\n'
        f'  "results": [{",".join(results)}]\n'
        "}\n")
    sys.stdout.write(output)
    if dry_run == 0:
        # A partial verdict means the gate FAILED: at least one verifier passed
        # and at least one failed (a framework-edit whose test gate went red is
        # the canonical case). It used to fall through to "success"/reward 1.0,
        # so every learning ledger recorded a failed gate as a clean pass.
        #
        # The canonical execution_traces CHECK (db/migrations/0054) admits only
        # ('success','failure','pending','running','vacuous','blocked') — there
        # is no 'partial' member, and _safe_trace_write swallows the
        # IntegrityError, which would leave the row stuck at 'running'. So a
        # partial verdict is recorded as 'failure' and the reward carries the
        # distinction instead: 0.5, strictly below pass's 1.0 and above fail's
        # 0.0, so partial is visible as its own outcome rather than laundered
        # into either neighbour.
        if verdict == "partial":
            status = "failure"
        elif verdict == "fail":
            status = "failure"
        elif verdict == "vacuous":
            status = "vacuous"
        else:
            status = "success"
        payload = {
            "trace_id": trace_id,
            "task_class": task_class,
            "status": status,
            "verifier_output": {"verdict": verdict},
            # This reward is grounded in a real verifier verdict, unlike the
            # exit-status stamps every node trace carries. Declare it before
            # enrich_stage_trace so it is not relabelled exit_status@v1.
            "reward_source": "verifier@v1",
        }
        if verdict == "partial":
            payload["reward_value"] = 0.5
            payload["reward_anchor"] = float(os.environ.get("MO_REWARD_ANCHOR", "0.5"))
            payload["reward_direction"] = "higher_is_better"
        _safe_trace_write(trace_store.enrich_stage_trace(
            payload, node_type="verifier", verdict=verdict), db)
        _record_post_run(
            trace_id=trace_id,
            verdict=verdict,
            artifact_path=artifact_path,
            task_class=task_class,
            pass_count=pass_count,
            fail_count=fail_count,
            results=results,
            run_dir=run_dir or "",
            db=db,
        )
    if verdict == "vacuous" and abstained:
        # Every declared verifier declined to judge the artifact. "nothing was
        # measured" is not "nothing is wrong": exiting 0 here made the CLI's
        # process contract contradict its own verdict (docs/architecture/
        # verification-stack.md: the path ends vacuous/fail, never pass), and
        # ``mini-ork run`` copies this code straight into the run's exit.
        # ABSTAIN_RC (3) mirrors the node-level abstain code so a caller can tell
        # "could not measure" from "refuted" (1). A recipe that declares NO
        # verifiers keeps its historical exit — that empty-contract hole is a
        # separate follow-up, not conflated into this one.
        return ABSTAIN_RC
    return 1 if verdict == "fail" else 0


if __name__ == "__main__":
    raise SystemExit(main())
