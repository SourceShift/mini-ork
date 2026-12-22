#!/usr/bin/env python3
"""framework-edit spec-tests preflight.

Runs the blind spec tests on the UNCHANGED tree, before the implementer is paid
for, and sends the author back once when a test is broken in its own code.

`spec-tests.py` already abstains on such a suite, but only after a full
implementer run. Of the 12 framework-edit runs whose last spec-test result was a
failure, all 12 carried a defect report against the test itself
(docs/research/2026-12-22-coding-agent-verification-literature.md).

What counts as broken is narrower here than in `spec-tests.py`. On an unchanged
tree a missing file, key or attribute is usually the feature that does not exist
yet, so only faults that no change to the target could repair are reported:

  * the file does not parse;
  * pytest fixture misuse;
  * an undefined name, or an attribute the standard library does not have;
  * a call with the wrong arguments to a helper the spec file itself defines;
  * a helper's own `mkdir` failing;
  * a helper's SQL statement bound to the wrong number of values.

A module or attribute the change has yet to add hides everything behind it, so
such a file is run a second time with stubs for the missing names. Only the same
narrow faults are read from that second run.

The suite runs in a throwaway `git archive` copy of HEAD: a test that writes into
its working directory must not leave files that are later read as the
implementer's change.

Some tests run fine and still cannot be passed: two assertions contradict each
other, or a fixture computes the wrong value. ``MO_SPEC_JUDGES`` names lanes from
two or more model families that read the kickoff and the tests and list such tests. Only a test
that two of them name goes back, because one judge alone names a test in many
good suites (docs/research/2026-12-22-coding-agent-verification-literature.md).

This check says nothing about the change, so every passing envelope is
`status: "vacuous"` and contributes to no verification level. It fails at most
once per run: with the author's round spent, with revise rounds off, or inside a
recovery closure, defects are reported and the run goes on.

Env: MINI_ORK_RUN_DIR, MO_TARGET_CWD (as spec-tests.py);
MO_SPEC_PREFLIGHT=0 turns it off; MO_SPEC_PREFLIGHT_TIMEOUT_S caps each pytest
process (default 120). MO_SPEC_JUDGES="lane_a,lane_b" asks those provider lanes
(off by default; one paid call per lane, at most once per run).
"""
from __future__ import annotations

import ast
import importlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

NAME = "spec-tests-preflight"
AUTHOR_NODE = "spec_test_author"
DEFAULT_TIMEOUT_S = 120
# The executor stops a verifier after 1500 s; the judges run beside pytest.
JUDGE_TIMEOUT_S = 600
JUDGE_MAX_CHARS = 200_000
_MISSING_RE = re.compile(
    r"\b(?:ModuleNotFoundError|ImportError)\b|module '[^']+' has no attribute")
_GUARD_RE = re.compile(
    r"\bsys\.(?:platform|version_info)\b|\bos\.name\b|\bplatform\.\w+\(|\bhasattr\("
    r"|\bskipif\b|\bexcept\b[^:\n]*\b(?:AttributeError|ImportError|ModuleNotFoundError)\b")
_CERTAIN_TYPES = frozenset({
    "NameError", "UnboundLocalError", "SyntaxError", "IndentationError"})
_MKDIR_TYPES = frozenset({"FileNotFoundError", "FileExistsError"})

# Loaded with `-p`. Missing modules and attributes under the target's own
# top-level packages resolve to an inert stub; third-party imports still fail.
_STUB_PLUGIN = '''\
import builtins
import importlib.abc
import importlib.machinery
import os
import re
import sys
from unittest.mock import MagicMock

_ROOTS = set(filter(None, os.environ.get("MO_PREFLIGHT_STUB_ROOTS", "").split(",")))
_NAME = re.compile(r"cannot import name '([^']+)' from '([^']+)'")


def _missing(name):
    if name.startswith("__"):
        raise AttributeError(name)
    return MagicMock(name=name)


class _Loader(importlib.abc.Loader):
    def create_module(self, spec):
        return None

    def exec_module(self, module):
        module.__path__ = []
        module.__file__ = os.path.join(os.getcwd(), *module.__name__.split(".")) + ".py"
        module.__getattr__ = _missing


class _Finder(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name.partition(".")[0] not in _ROOTS:
            return None
        return importlib.machinery.ModuleSpec(name, _Loader(), is_package=True)


sys.meta_path.append(_Finder())
_real_import = builtins.__import__


def _import(name, globals=None, locals=None, fromlist=(), level=0):
    for _ in range(len(fromlist or ()) + 1):
        try:
            return _real_import(name, globals, locals, fromlist, level)
        except ImportError as exc:
            hit = _NAME.search(str(exc))
            module = sys.modules.get(hit.group(2)) if hit else None
            if module is None or hit.group(2).partition(".")[0] not in _ROOTS:
                raise
            setattr(module, hit.group(1), MagicMock(name=hit.group(1)))
    return _real_import(name, globals, locals, fromlist, level)


builtins.__import__ = _import


def pytest_runtest_setup(item):
    for name, module in list(sys.modules.items()):
        if name.partition(".")[0] in _ROOTS and "__getattr__" not in vars(module):
            module.__getattr__ = _missing
'''


_JUDGE_PROMPT = '''\
You check acceptance tests that were written from a specification alone, before the feature exists.
The tests decide whether an implementation is accepted, so a test that a correct implementation cannot pass is a defect.

Report a test only when you can show that NO implementation that follows the specification passes it, or that it rejects an implementation the specification clearly allows:
- two assertions, or an assertion and the test's own fixture, contradict each other;
- the assertion contradicts the specification;
- the test's own helper or fixture computes the wrong value, so the expected value can never appear;
- the test demands an exact name, text, path, order or format that the specification does not state and that a correct implementation could reasonably choose differently.

Do not report: a feature that does not exist yet, style, weak or missing tests, or anything you are not sure of. You cannot see the repository. When a test relies on repository code you cannot see, assume the test is right about it.

Reply with one JSON object and nothing else:
{"defects": [{"test": "<file name>::<test function name>", "kind": "contradiction|against_spec|broken_fixture|unstated_detail", "quote": "<the exact line of the test>", "why": "<one or two sentences>"}]}
An empty list is the normal answer.

===== SPECIFICATION =====
%s

===== TESTS =====
%s
'''


def _load_sibling(filename: str):
    """Another verifier of this recipe, for the parsers it already has."""
    path = os.path.join(os.path.dirname(os.path.realpath(__file__)), filename)
    spec = importlib.util.spec_from_file_location(
        "mini_ork_" + filename[:-3].replace("-", "_"), path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _timeout() -> int:
    raw = os.environ.get("MO_SPEC_PREFLIGHT_TIMEOUT_S", "").strip()
    try:
        return max(1, int(raw)) if raw else DEFAULT_TIMEOUT_S
    except ValueError:
        return DEFAULT_TIMEOUT_S


def can_send_back(run_dir: str) -> bool:
    """Whether a failure here would reach the author instead of ending the run."""
    if os.path.isdir(os.path.join(run_dir, "revise", AUTHOR_NODE)):
        return False
    if (os.environ.get("MINI_ORK_RECOVERY_CLOSURE", "").strip()
            or os.environ.get("MINI_ORK_RECOVERY_FROM", "").strip()):
        return False
    try:
        return int(os.environ.get("MO_REVISE_ROUNDS", "").strip() or 2) > 0
    except ValueError:
        return True


def export_tree(target: str, dest: str, ref: str = "HEAD") -> str:
    """Unpack ``ref`` of ``target`` into ``dest``; the reason it could not, or ''."""
    archive = os.path.join(dest, "..", "tree.tar")
    for argv in (["git", "-C", target, "archive", "--format=tar", "-o", archive, ref],
                 ["tar", "-xf", archive, "-C", dest]):
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return f"{argv[0]}: {exc}"
        if done.returncode != 0:
            return f"{argv[0]}: {done.stderr.strip()[:300]}"
    return ""


def _top_level_packages(tree: str) -> list[str]:
    names = []
    for entry in sorted(os.listdir(tree)):
        full = os.path.join(tree, entry)
        if entry.endswith(".py"):
            names.append(entry[:-3])
        elif entry.isidentifier() and os.path.isdir(full):
            names.append(entry)
    return names


def _lacks(module: str, attr: str) -> bool:
    """Whether standard-library ``module`` certainly has no ``attr`` here."""
    try:
        # A submodule is an attribute only once something imports it.
        return not (hasattr(importlib.import_module(module), attr)
                    or importlib.util.find_spec(module).submodule_search_locations is not None)
    except Exception:  # noqa: BLE001 — winreg and others exist on some platforms only
        return False


def static_faults(spec_dir: str, name: str) -> list[str]:
    """Undefined names, and attributes missing from a standard-library module."""
    path = os.path.join(spec_dir, name)
    try:
        source = Path(path).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=path)
    except (OSError, SyntaxError, ValueError):
        return []  # an unparsable file is already reported as such
    found = []
    modules: dict[str, str] = {}
    rebound = {n.id for n in ast.walk(tree)
               if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    rebound |= {a.arg for a in ast.walk(tree) if isinstance(a, ast.arg)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in sys.stdlib_module_names:
                    modules[alias.asname or alias.name] = alias.name
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load)
                and isinstance(node.value, ast.Name)):
            continue
        module = modules.get(node.value.id)
        # `sys` gains attributes at runtime (`last_value`), and a file that tests
        # for the platform may use a name that only another platform has.
        if (module is None or node.value.id in rebound or node.attr.startswith("last_")
                or _GUARD_RE.search(source) or not _lacks(module, node.attr)):
            continue
        found.append(f"{name}:{node.lineno}: module '{module}' has no attribute "
                     f"'{node.attr}'")
    try:
        lint = subprocess.run(
            [sys.executable, "-m", "ruff", "check", "--isolated", "--select", "F821",
             "--output-format", "concise", "--no-cache", path],
            capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return found  # ruff is a dev tool; execution still reports NameError
    for line in lint.stdout.splitlines():
        hit = re.search(r":(\d+):\d+: F821 (.+)$", line)
        if hit:
            found.append(f"{name}:{hit.group(1)}: {hit.group(2)}")
    return found


def certain_faults(st, output: str, spec_dir: str, name: str) -> list[str]:
    """Faults in ``name`` that no change to the target tree could repair."""
    found = [f"{name}::{unit}: {reason}"
             for unit, reason in st.harness_defects(output).items()]
    for record in st._self_inflicted_records(output, spec_dir):
        if record["file"] != name:
            continue
        exc, line_no = record["exc"], record["line"]
        if exc in _MKDIR_TYPES:
            try:
                source = Path(spec_dir, name).read_text(encoding="utf-8").splitlines()
                certain = "mkdir(" in source[line_no - 1]
            except (OSError, IndexError):
                certain = False
        else:
            # A TypeError only becomes a record here when it is an arity error
            # on a callable the spec file defines, or was raised in a helper;
            # the helper case is not certain before the change exists.
            certain = (exc in _CERTAIN_TYPES or record["arity"]
                       or "Incorrect number of bindings" in record["message"])
        if certain:
            found.append(f"{name}::{record['unit']}: {record['reason']} — {record['message']}")
    return found


def check(run_dir: str, target: str, log, ref: str = "HEAD") -> dict:
    """``{"defects": [...], "note": str, "already_green": [...]}``."""
    st = _load_sibling("spec-tests.py")
    spec_dir = st.spec_dir(run_dir)
    files = st.spec_files(spec_dir)
    result: dict = {"files": files, "defects": [], "already_green": [], "note": ""}
    if not files:
        result["note"] = "no spec tests authored"
        return result
    selected, deselected, unparsable = st.classify(files, spec_dir)
    for name in unparsable:
        reason = st._parse_error_reason(os.path.join(spec_dir, name))
        result["defects"].append(f"{name}: {reason or 'the file does not parse'}")

    timeout = _timeout()
    stopped: list[str] = []
    with tempfile.TemporaryDirectory(prefix="spec-preflight-") as tmp:
        tree = os.path.join(tmp, "tree")
        plugins = os.path.join(tmp, "plugins")
        os.makedirs(tree)
        os.makedirs(plugins)
        problem = export_tree(target, tree, ref)
        if problem:
            result["note"] = f"could not copy the target tree: {problem}"
            return result
        with open(os.path.join(plugins, "mo_preflight_stubs.py"), "w",
                  encoding="utf-8") as fh:
            fh.write(_STUB_PLUGIN)
        # `spec_cwd()` reads this: pytest's cwd, its PYTHONPATH and the
        # in-repo test applied to traceback frames must all mean the copy.
        previous = os.environ.get("MO_TARGET_CWD")
        os.environ["MO_TARGET_CWD"] = tree
        try:
            env = st.spec_env()
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            stub_env = dict(env)
            stub_env["PYTHONPATH"] = os.pathsep.join([tree, plugins])
            stub_env["MO_PREFLIGHT_STUB_ROOTS"] = ",".join(_top_level_packages(tree))
            for name in files:
                if name in unparsable:
                    continue
                skip = [arg for nodeid in deselected if nodeid.startswith(name + "::")
                        for arg in ("--deselect", nodeid)]
                path = os.path.join(spec_dir, name)
                argv = st._pytest_argv(spec_dir, "-rA", *skip)
                argv[argv.index(spec_dir)] = path
                _rc, timed_out, output = st._run_pytest(argv, timeout, env=env)
                log.write(f"===== {name} on the unchanged tree =====\n{output}\n")
                # Output that was cut off is no evidence against a test.
                faults = [] if timed_out else certain_faults(st, output, spec_dir, name)
                passed = {item for kind, item in st.summary_entries(output)
                          if kind == "PASSED"}
                result["already_green"] += sorted(
                    n for n in selected
                    if n.startswith(name + "::") and n in passed)
                faults += static_faults(spec_dir, name)
                if not faults and not timed_out and _MISSING_RE.search(output):
                    _rc, timed_out, output = st._run_pytest(
                        [*argv, "-p", "mo_preflight_stubs"], timeout, env=stub_env)
                    log.write(f"===== {name} with missing modules stubbed =====\n"
                              f"{output}\n")
                    faults = [] if timed_out else certain_faults(st, output, spec_dir, name)
                if timed_out:
                    stopped.append(name)
                result["defects"] += faults
        finally:
            if previous is None:
                os.environ.pop("MO_TARGET_CWD", None)
            else:
                os.environ["MO_TARGET_CWD"] = previous
    result["defects"] = list(dict.fromkeys(result["defects"]))
    if stopped:
        result["note"] = f"stopped after {timeout} s, so not fully checked: {', '.join(stopped)}"
    return result


def ask_judge(lane: str, prompt: str) -> dict:
    """One lane's ``{test as it named it: why}``, or a note saying why it gave none."""
    from mini_ork.dispatch.models import DispatchRequest
    from mini_ork.dispatch.providers import dispatch_model, provider_for_model
    from mini_ork.dispatch.telemetry import persist_call
    from mini_ork.verify.panel_heterogeneity import default_db_path

    answer: dict = {"lane": lane, "named": {}, "note": ""}
    try:
        # Everything it needs is in the prompt, so it gets an empty folder.
        with tempfile.TemporaryDirectory(prefix="spec-judge-") as scratch:
            reply = dispatch_model(DispatchRequest(
                model=lane, prompt=prompt, timeout_s=JUDGE_TIMEOUT_S, max_turns=3,
                cwd=scratch, env={"MO_RESOLVED_NODE_TOOLS": "Read|", "MO_MCP_SERVERS": "",
                                  "MO_RESUME_SESSION_ID": ""}))
    except Exception as exc:  # noqa: BLE001 — a missing answer is no agreement
        answer["note"] = f"{type(exc).__name__}: {exc}"[:300]
        return answer
    try:
        persist_call(default_db_path(), reply, provider=provider_for_model(reply.model),
                     feature_name=f"{NAME}-judge", actor=lane,
                     run_id=os.environ.get("MINI_ORK_RUN_ID") or None)
    except Exception as exc:  # noqa: BLE001 — the ledger must not end a run
        sys.stderr.write(f"{NAME}: the call to {lane} was not recorded: {exc}\n")
    if not reply.ok:
        answer["note"] = f"no answer: {reply.error}"[:300]
        return answer
    try:
        text = reply.text[reply.text.index("{"):reply.text.rindex("}") + 1]
        named: dict[str, str] = {}
        for item in json.loads(text)["defects"]:
            test = str(item["test"]).split("[")[0].split("/")[-1].strip(" `()")
            named.setdefault(test, " ".join(str(item["why"]).split())[:400])
        answer["named"] = named
    except (ValueError, KeyError, TypeError) as exc:
        answer["note"] = f"unreadable answer: {type(exc).__name__}: {exc}"[:300]
    return answer


def resolve(named: str, selected: list[str]) -> str:
    """The one selected test a judge means, or '' when it could be several."""
    *where, test = named.split("::")
    hits = [n for n in selected
            if n.split("::")[-1] == test and set(where) <= set(n.split("::"))]
    return hits[0] if len(hits) == 1 else ""


def judge(run_dir: str, lanes: list[str]) -> dict:
    """``{"answers": [...], "doubted": {nodeid: {lane: why}}, "note": str}``."""
    from mini_ork.verify.panel_heterogeneity import lane_family

    result: dict = {"answers": [], "doubted": {}, "note": ""}
    if os.environ.get("MO_REMOTE_NODE", "").strip() == "1":
        result["note"] = "not asked: a remote node has no provider keys"
        return result
    # Two lanes of one family tend to make the same mistake, so their agreement
    # says less than it seems to.
    family = {lane: lane_family(lane) for lane in lanes}
    if len(set(family.values())) < 2:
        result["note"] = "MO_SPEC_JUDGES needs lanes from two model families"
        return result
    st = _load_sibling("spec-tests.py")
    spec_dir = st.spec_dir(run_dir)
    files = st.spec_files(spec_dir)
    kickoff, _source = _load_sibling("kickoff-contract.py").kickoff_source(run_dir)
    if not files or not kickoff.strip():
        result["note"] = "no kickoff to judge against" if files else "no spec tests authored"
        return result
    prompt = _JUDGE_PROMPT % (kickoff, "\n\n".join(
        f"##### {name}\n{Path(spec_dir, name).read_text(encoding='utf-8')}" for name in files))
    if len(prompt) > JUDGE_MAX_CHARS:
        result["note"] = f"too long to judge ({len(prompt)} characters)"
        return result
    with ThreadPoolExecutor(len(lanes)) as pool:
        result["answers"] = list(pool.map(lambda lane: ask_judge(lane, prompt), lanes))
    selected, _deselected, _unparsable = st.classify(files, spec_dir)
    found: dict[str, dict[str, str]] = {}
    for answer in result["answers"]:
        for test, why in answer["named"].items():
            nodeid = resolve(test, selected)
            if nodeid:
                found.setdefault(nodeid, {}).setdefault(answer["lane"], why)
    result["doubted"] = {nodeid: named for nodeid, named in found.items()
                         if len({family[lane] for lane in named}) > 1}
    return result


def _envelope(result: dict, run_dir: str, evidence: str) -> dict:
    defects = result["defects"]
    judges = result.get("judges")
    doubted = judges["doubted"] if judges else {}
    blocked = bool(defects or doubted) and can_send_back(run_dir)
    envelope: dict = {
        "verifier": NAME,
        "pass": not blocked,
        "verdict": "fail" if blocked else "vacuous",
        "evidence_path": evidence,
        "files": result["files"],
        "defects": defects,
        "already_green": result["already_green"],
        "checks": [{
            "name": "spec-tests-runnable",
            "expected": "no spec test is broken in its own code",
            "actual": "; ".join(defects) or result["note"] or "no fault found",
            "pass": not defects,
            "gating": bool(defects) and blocked,
        }],
    }
    if judges:
        silent = [f"{a['lane']}: {a['note']}" for a in judges["answers"] if a["note"]]
        envelope["judges"] = judges
        envelope["checks"].append({
            "name": "spec-tests-passable",
            "expected": "no spec test is named by two judges as impossible to pass",
            "actual": ("; ".join(doubted) or judges["note"] or "; ".join(silent)
                       or "the judges agree on no test"),
            "pass": not doubted,
            "gating": bool(doubted) and blocked,
        })
    if blocked:
        envelope["reasons"] = [
            "This spec test is broken in its own code, so no implementation can pass "
            f"it. Fix the test, not the requirement it checks. {defect}"
            for defect in defects]
        envelope["reasons"] += [
            f"{len(named)} reviewers who read only the kickoff and the tests say that no "
            f"implementation that follows the kickoff can pass {nodeid}. They may be "
            "wrong: check it against the kickoff and the test's own fixture. If they are "
            "right, fix the test, not the requirement it checks; if not, leave it as it "
            "is. " + " | ".join(f"{lane}: {why}" for lane, why in named.items())
            for nodeid, named in doubted.items()]
        envelope["reason"] = "; ".join([*defects, *doubted])
    else:
        envelope["status"] = "vacuous"
        envelope["note"] = result["note"] or (
            "defects reported; the author's round is spent or unavailable"
            if defects or doubted else "spec tests run on the unchanged tree")
    return envelope


def main() -> int:
    run_dir = (os.environ.get("MINI_ORK_RUN_DIR") or "").strip()
    if not run_dir:
        sys.stderr.write(f"{NAME}: MINI_ORK_RUN_DIR is not set\n")
        return 1
    evidence = os.path.join(run_dir, f"verifier-{NAME}.log")
    result: dict = {"files": [], "defects": [], "already_green": [], "note": ""}
    with open(evidence, "w", encoding="utf-8") as log:
        if os.environ.get("MO_SPEC_PREFLIGHT", "1").strip() == "0":
            result["note"] = "disabled by MO_SPEC_PREFLIGHT=0"
        else:
            lanes = list(dict.fromkeys(filter(None, (
                lane.strip() for lane in os.environ.get("MO_SPEC_JUDGES", "").split(",")))))
            with ThreadPoolExecutor(1) as pool:
                # Nobody would act on the answer once the author's round is spent.
                judging = (pool.submit(judge, run_dir, lanes)
                           if lanes and can_send_back(run_dir) else None)
                try:
                    st = _load_sibling("spec-tests.py")
                    result = check(run_dir, st.spec_cwd(), log)
                except Exception as exc:  # noqa: BLE001 — a broken preflight must not end a run
                    result["note"] = f"preflight could not run: {type(exc).__name__}: {exc}"
                    sys.stderr.write(f"{NAME}: {result['note']}\n")
                if judging is not None:
                    try:
                        result["judges"] = judging.result()
                    except Exception as exc:  # noqa: BLE001 — as above
                        result["judges"] = {"answers": [], "doubted": {},
                                            "note": f"{type(exc).__name__}: {exc}"[:300]}
                    log.write(f"===== judges =====\n{json.dumps(result['judges'], indent=2)}\n")
    envelope = _envelope(result, run_dir, evidence)
    blob = json.dumps(envelope, indent=2)
    Path(run_dir, f"verifier_{NAME}.json").write_text(blob + "\n", encoding="utf-8")
    sys.stdout.write(blob + "\n")
    return 0 if envelope["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
