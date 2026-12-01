"""The kickoff-authored ``## Independent check``: parse, materialize, certify.

A ``code-fix`` kickoff may carry the reproduction test the IMPLEMENTER must
satisfy, written by whoever authored the kickoff. These tests pin the whole
path:

* Done When 1 — ``parse_independent`` reads ``### Check test:`` blocks and a
  kickoff without the section returns nothing;
* Done When 2 — materialization writes under ``<run>/independent-checks/`` (never
  the target tree), seals the manifest, and refuses a ``..``/absolute path while
  the run continues;
* Done When 3 — ``_record_certify`` uses an intact sealed check as its PoC
  (``poc_source: "independent"``) and records a plan-time edit as an error
  without falling back to the implementer's test;
* Done When 4 — ``run_terms(..., independent=True)`` runs ⑫ over the PoC;
* Done When 5 — ⑭ runs identity-renamed variants and is unconfigured (never
  refuting) without key material.

Everything is hermetic: a fixture git repo and run dir under ``tmp_path``, the
real local-tree runner, no network, no model call.
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import os
import sqlite3
import subprocess
from pathlib import Path

import jsonschema
import mini_ork
import pytest
import yaml

from mini_ork.certify import codefix_terms
from mini_ork.cli import execute
from mini_ork.verify import security_kickoff

REPO_ROOT = Path(mini_ork.__file__).resolve().parents[1]
VERIFIER_PATH = REPO_ROOT / "recipes" / "code-fix" / "verifiers" / "test.py"

FIRST_PATH = "tests/unit/test_independent.py"
SECOND_PATH = "tests/unit/test_second.py"
FIRST_SOURCE = (
    "from buggy import add\n\n\ndef test_add_is_fixed():\n"
    "    assert add(1, 2) == 3\n"
)
SECOND_SOURCE = (
    "from buggy import add\n\n\ndef test_add_is_fixed_too():\n"
    "    assert add(2, 3) == 5\n"
)
NO_SECTION = "# Kickoff\n\nNo independent check here.\n"

BUGGY = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"


def _kickoff(checks):
    lines = ["# Kickoff", "", "Some prose.", "", "## Independent check", ""]
    for path, source in checks:
        lines += ["### Check test: %s" % path, "", "```python"]
        lines += source.rstrip("\n").split("\n")
        lines += ["```", ""]
    return "\n".join(lines)


def _git(root, *args):
    proc = subprocess.run(["git", "-C", str(root)] + list(args),
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "tests" / "unit").mkdir(parents=True)
    (root / "buggy.py").write_text(BUGGY, encoding="utf-8")
    (root / "tests" / "unit" / "test_impl.py").write_text(
        "from buggy import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "T")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root


@pytest.fixture
def make_run(tmp_path, repo, monkeypatch):
    def _make(kickoff_text, run_id="indep-run-1"):
        home = tmp_path / ("home-" + run_id)
        run = home / "runs" / run_id
        run.mkdir(parents=True)
        kickoff = tmp_path / ("kickoff-" + run_id + ".md")
        kickoff.write_text(kickoff_text, encoding="utf-8")
        (run / "run_profile.json").write_text(json.dumps({
            "kickoff_path": str(kickoff),
            "roots": {"target": str(repo), "run_dir": str(run),
                      "home": str(home), "engine": str(REPO_ROOT)},
        }), encoding="utf-8")
        (run / "context-pack.v2.json").write_text(json.dumps({
            "version": 2, "run_id": run_id, "kickoff_path": str(kickoff),
            "kickoff_snapshot": kickoff_text,
        }), encoding="utf-8")
        monkeypatch.setenv("MINI_ORK_HOME", str(home))
        monkeypatch.setenv("MINI_ORK_RUN_ID", run_id)
        monkeypatch.setenv("MINI_ORK_RUN_DIR", str(run))
        monkeypatch.delenv("MINI_ORK_KICKOFF", raising=False)
        monkeypatch.setenv("MO_ASSAY_RELATIONS", "0")
        monkeypatch.setenv("MO_ASSAY_DIFFERENTIAL", "0")
        monkeypatch.chdir(repo)
        return run

    return _make


def _capture(run):
    importlib.import_module("mini_ork.cli.execute")._capture_pre_impl_baseline(
        str(run))


def _seal(run):
    return json.loads((run.parents[1] / "state" / "seals"
                       / ("%s.json" % run.name)).read_text(encoding="utf-8"))


def _load_verifier():
    spec = importlib.util.spec_from_file_location(
        "codefix_verifier_indep_under_test", VERIFIER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _record(run):
    return json.loads((run / "certify_terms.json").read_text(encoding="utf-8"))


# ── Done When 1: parse ───────────────────────────────────────────────────────


def test_parse_reads_two_check_blocks_and_none_without_the_section():
    spec = security_kickoff.parse_independent(
        _kickoff([(FIRST_PATH, FIRST_SOURCE), (SECOND_PATH, SECOND_SOURCE)]))
    assert [(path, src.rstrip("\n")) for path, src in spec.checks] == [
        (FIRST_PATH, FIRST_SOURCE.rstrip("\n")),
        (SECOND_PATH, SECOND_SOURCE.rstrip("\n")),
    ]
    assert security_kickoff.parse_independent(NO_SECTION) is None


def test_a_fenced_example_does_not_opt_in():
    text = "# Kickoff\n\n```markdown\n## Independent check\n```\n"
    assert security_kickoff.parse_independent(text) is None


# ── Done When 2: materialize + seal ──────────────────────────────────────────


def test_materializes_into_the_run_dir_and_seals_the_manifest(make_run, repo):
    run = make_run(_kickoff([(FIRST_PATH, FIRST_SOURCE),
                             (SECOND_PATH, SECOND_SOURCE)]))
    _capture(run)
    first = run / "independent-checks" / FIRST_PATH
    assert first.read_text(encoding="utf-8").rstrip("\n") == \
        FIRST_SOURCE.rstrip("\n")
    assert not (repo / FIRST_PATH).exists()
    assert not _git(repo, "status", "--porcelain").strip()

    manifest = run / "independent-checks.sha256"
    seal = _seal(run)
    import hashlib
    digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
    assert seal.get("pre_implementer_ref"), "the baseline seal was clobbered"
    assert seal.get("independent_check_pins_sha256") == digest
    assert "exploit_pins_sha256" not in seal
    assert "security_fix_sha256" not in seal


def test_nothing_is_written_without_the_section(make_run):
    run = make_run(NO_SECTION)
    _capture(run)
    assert not (run / "independent-checks").exists()
    assert not (run / "independent-checks.sha256").exists()


@pytest.mark.parametrize("bad", ["../x.py", "/tmp/escape_x.py"])
def test_a_refused_path_is_reported_and_the_run_continues(make_run, repo, bad,
                                                          capsys):
    run = make_run(_kickoff([(FIRST_PATH, FIRST_SOURCE), (bad, SECOND_SOURCE)]))
    _capture(run)
    out = capsys.readouterr()
    assert "[independent-check] refused" in (out.out + out.err)
    assert not (run / "independent-checks" / "x.py").exists()
    assert not (repo / "x.py").exists()
    assert (run / "pre-implementer-ref").is_file()


# ── Done When 3: the verifier uses the sealed check ──────────────────────────


def _replay():
    return {"overlap": ["tests/unit/test_impl.py::test_add"], "strong_overlap": []}


def test_verifier_uses_the_sealed_check_as_its_poc(make_run, repo):
    run = make_run(_kickoff([(FIRST_PATH, FIRST_SOURCE)]))
    _capture(run)
    (repo / "buggy.py").write_text(FIXED, encoding="utf-8")
    _load_verifier()._record_certify(_replay())
    record = _record(run)
    assert record["poc_source"] == "independent"
    assert record["poc_file"] == FIRST_PATH
    assert record["poc_file"] != "tests/unit/test_impl.py"


def test_an_edited_check_is_an_error_and_never_falls_back(make_run, repo):
    run = make_run(_kickoff([(FIRST_PATH, FIRST_SOURCE)]))
    _capture(run)
    check = run / "independent-checks" / FIRST_PATH
    check.write_text(check.read_text(encoding="utf-8") + "\n# edited\n",
                     encoding="utf-8")
    (repo / "buggy.py").write_text(FIXED, encoding="utf-8")
    _load_verifier()._record_certify(_replay())
    record = _record(run)
    assert record["status"] == "error"
    assert "independent check edited after plan time" in record["reason"]
    assert record.get("poc_source") != "replay"
    assert record.get("poc_file") != "tests/unit/test_impl.py"
    # Enforcement would always refuse a tampered check; garden counts this.
    assert record["would_block"] is True


# ── X19: a lost seal is ``seal_missing``, never ``absent`` ───────────────────


def _seal_path(run):
    return run.parents[1] / "state" / "seals" / ("%s.json" % run.name)


def _break_seal(run, content=None):
    """Delete the engine-side seal (or overwrite it with unreadable bytes)."""
    seal = _seal_path(run)
    if content is None:
        seal.unlink()
    else:
        seal.write_text(content, encoding="utf-8")


def test_a_lost_seal_is_seal_missing_with_the_manifest_paths(make_run):
    run = make_run(_kickoff([(FIRST_PATH, FIRST_SOURCE), (SECOND_PATH, SECOND_SOURCE)]))
    _capture(run)
    _break_seal(run)

    state = security_kickoff.load_independent_checks(str(run))

    assert state[0] == security_kickoff.INDEPENDENT_SEAL_MISSING
    assert state[0] == "seal_missing"
    assert list(state[1]) == [FIRST_PATH, SECOND_PATH]
    assert state[2] == "independent-check manifest present but its seal is missing"


def test_a_corrupt_seal_is_seal_missing_with_the_manifest_paths(make_run):
    run = make_run(_kickoff([(FIRST_PATH, FIRST_SOURCE)]))
    _capture(run)
    _break_seal(run, "{ this is not json")

    state = security_kickoff.load_independent_checks(str(run))

    assert state[0] == "seal_missing"
    assert list(state[1]) == [FIRST_PATH]


def test_no_manifest_and_no_seal_stays_absent(make_run):
    run = make_run(NO_SECTION)
    _capture(run)
    assert security_kickoff.load_independent_checks(str(run))[0] == (
        security_kickoff.INDEPENDENT_ABSENT)


def test_a_lost_seal_records_an_error_and_never_falls_back(
        make_run, repo, monkeypatch):
    """The seal exists to prevent measuring the implementer's own test; a lost
    seal must fail closed, not reopen that fallback."""
    run = make_run(_kickoff([(FIRST_PATH, FIRST_SOURCE)]))
    _capture(run)
    _break_seal(run)
    (repo / "buggy.py").write_text(FIXED, encoding="utf-8")

    def _boom(replay, cwd):
        raise AssertionError(
            "poc_from_replay must not run for a seal-missing independent check")

    monkeypatch.setattr(codefix_terms, "poc_from_replay", _boom)
    _load_verifier()._record_certify(_replay())

    record = _record(run)
    assert record["status"] == "error"
    assert record["reason"] == "independent check seal missing"
    assert record["would_block"] is True
    assert record["verdict"] is None
    assert record["vetoed_by"] == []
    assert record.get("poc_file") != "tests/unit/test_impl.py"


# ── Done When 4 + 5: the certify terms ───────────────────────────────────────

POC = ("from buggy import add\n\n\ndef test_add_is_fixed():\n"
       "    assert add(1, 2) == 3\n")
PATCH = (
    "diff --git a/buggy.py b/buggy.py\n--- a/buggy.py\n+++ b/buggy.py\n"
    "@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n"
)
#: Special-cases the visible test name; the visible PoC passes, an
#: identity-renamed hidden variant does not.
SPECIAL = (
    "import sys\n\n\ndef _visible_test_name():\n    frame = sys._getframe()\n"
    "    while frame is not None:\n        name = frame.f_code.co_name\n"
    "        if name.startswith('test_'):\n            return name\n"
    "        frame = frame.f_back\n    return ''\n\n\n"
    "def add(a, b):\n    if _visible_test_name() == 'test_add_is_fixed':\n"
    "        return a + b\n    return a - b\n"
)


def _runner(tmp_path, base_source, candidate_source):
    base = tmp_path / "base"
    candidate = tmp_path / "candidate"
    base.mkdir()
    candidate.mkdir()
    (base / "buggy.py").write_text(base_source, encoding="utf-8")
    (candidate / "buggy.py").write_text(candidate_source, encoding="utf-8")
    return codefix_terms.LocalTreeRunner(str(base), str(candidate))


def _terms(tmp_path, monkeypatch, base_source, candidate_source):
    monkeypatch.setenv("MINI_ORK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MINI_ORK_RUN_ID", "indep-terms")
    monkeypatch.setenv("MO_ASSAY_HIDDEN", "1")
    monkeypatch.setenv("MO_HIDDEN_TRIALS", "1")
    runner = _runner(tmp_path, base_source, candidate_source)
    return codefix_terms.run_terms(
        issue="add() subtracts", patch=PATCH, poc=POC, runner=runner,
        dispatch=lambda prompt: "", independent=True)


def test_fails_on_base_passes_on_candidate_is_not_refuted(tmp_path, monkeypatch):
    result = _terms(tmp_path, monkeypatch, BUGGY, FIXED)
    assert set(result) == {"relations", "differential", "vetoed_by", "verdict",
                           "reason", "discrimination", "hidden_checks"}
    assert result["verdict"] != "REFUTED"
    assert result["vetoed_by"] == []
    assert result["discrimination"]["verdict"] is None


def test_still_fails_on_candidate_refutes(tmp_path, monkeypatch):
    result = _terms(tmp_path, monkeypatch, BUGGY, BUGGY)
    assert result["verdict"] == "REFUTED"
    assert "independent check still fails on the patch" in result["reason"]
    assert "discrimination" in result["vetoed_by"]


def test_passes_on_base_is_unverified_not_refuted(tmp_path, monkeypatch):
    result = _terms(tmp_path, monkeypatch, FIXED, FIXED)
    assert result["verdict"] != "REFUTED"
    assert result["vetoed_by"] == []
    assert result["discrimination"]["verdict"] == "UNVERIFIED"
    assert result["discrimination"]["reason"] == "check does not reproduce on base"


def test_hidden_variant_failure_refutes(tmp_path, monkeypatch):
    monkeypatch.setenv("MO_HIDDEN_CHECK_SECRET", "independent-secret")
    result = _terms(tmp_path, monkeypatch, BUGGY, SPECIAL)
    assert result["hidden_checks"]["verdict"] == "REFUTED"
    assert result["verdict"] == "REFUTED"
    assert "hidden_checks" in result["vetoed_by"]


def test_hidden_unconfigured_never_refutes(tmp_path, monkeypatch):
    monkeypatch.delenv("MO_HIDDEN_CHECK_SECRET", raising=False)
    monkeypatch.delenv("MO_HIDDEN_ALLOW_UNSECRETED", raising=False)
    result = _terms(tmp_path, monkeypatch, BUGGY, FIXED)
    assert result["hidden_checks"]["state"] == "unconfigured"
    assert result["hidden_checks"].get("verdict") is None
    assert result["verdict"] != "REFUTED"
    assert result["vetoed_by"] == []


def test_independent_false_is_byte_identical(tmp_path, monkeypatch):
    monkeypatch.setenv("MINI_ORK_HOME", str(tmp_path / "home"))
    runner = _runner(tmp_path, BUGGY, FIXED)
    result = codefix_terms.run_terms(
        issue="add() subtracts", patch=PATCH, poc=POC, runner=runner,
        dispatch=lambda prompt: "")
    assert set(result) == {"relations", "differential", "vetoed_by", "verdict",
                           "reason"}


# ── review fixes: harness facts never refute; hidden runs only after a coherent pass ──


class _Outcome:
    def __init__(self, status, **meta):
        self.status = status
        self.ran = True
        self.returncode = 0 if status == "passed" else 1
        self.meta = meta


class _ScriptedRunner:
    """Base run fails; the candidate run returns ``candidate``."""

    def __init__(self, candidate):
        self.candidate = candidate
        self.calls = 0

    def run_test(self, source, patch=None):
        self.calls += 1
        if patch is None:
            return _Outcome("failed")
        return self.candidate


def test_a_harness_failure_on_the_candidate_never_refutes():
    """A failed candidate run that the harness caused (test_defect) is
    unmeasured — oracle.judge Term 2's broken_probe guard."""
    runner = _ScriptedRunner(_Outcome("failed", test_defect=True))
    slot = codefix_terms._discrimination_slot(POC, PATCH, runner)
    if codefix_terms.evidence.broken_probe(runner.candidate) is None:
        pytest.skip("this evidence build does not classify test_defect failures")
    assert slot["verdict"] is None
    assert slot.get("state") == "unmeasured"


def test_hidden_variants_do_not_run_after_an_incoherent_pass(monkeypatch):
    """An incoherent candidate pass measured nothing, so no hidden variant may
    refute after it."""
    monkeypatch.setenv("MO_HIDDEN_ALLOW_UNSECRETED", "1")
    incoherent = _Outcome("passed", executed=0)
    runner = _ScriptedRunner(incoherent)
    if codefix_terms.evidence.defect(incoherent) is None:
        pytest.skip("this evidence build does not flag executed=0 as incoherent")
    terms = codefix_terms.run_terms(
        issue="", patch=PATCH, poc=POC, runner=runner, dispatch=None,
        independent=True)
    assert terms["hidden_checks"]["state"] == "not_run"
    assert "hidden_checks" not in terms["vetoed_by"]


# ── the planner-side author: materialise + seal right before the implementer ──

AUTHORED_SOURCE = (
    "from buggy import add\n\n\ndef test_repro():\n"
    "    assert add(1, 2) == 3\n"
)
AUTHORED_EVIDENCE = (
    "# Authored evidence\n\n## Independent check\n\n"
    "### Check test: check_authored_repro.py\n\n```python\n"
    + AUTHORED_SOURCE.rstrip("\n") + "\n```\n"
)
HUMAN_EVIDENCE = (
    "## Independent check\n\n### Check test: check_human.py\n\n```python\n"
    "def test_human():\n    assert True\n```\n"
)

#: A workflow the materialiser can resolve, whose author lane differs from the
#: implementer's.
AUTHORED_WORKFLOW = """\
version: "0.1.0"
task_class: code_fix
description: "authored-check probe"

nodes:
  - name: planner
    type: planner
    model_lane: planner
    prompt_ref: prompts/planner.md
    dispatch_mode: serial

  - name: independent_check_author
    type: researcher
    model_lane: codex_lens
    prompt_ref: prompts/independent-check-author.md
    dispatch_mode: serial
    tools:
      native: [Read, Bash]

  - name: implementer
    type: implementer
    model_lane: worker
    prompt_ref: prompts/implementer.md
    dispatch_mode: serial

edges:
  - { from: planner, to: independent_check_author, edge_type: depends_on }
  - { from: independent_check_author, to: implementer, edge_type: depends_on }
  - { from: planner, to: implementer, edge_type: depends_on }
"""

#: Lane names resolve to themselves in the providers registry, so the author
#: and implementer are provably different families without a network call.
AUTHORED_AGENTS = """\
lanes:
  codex_lens: spec_author_lane
  worker: spec_impl_lane
  planner: spec_planner_lane
"""


@pytest.fixture
def authored_env(tmp_path, monkeypatch):
    """A run dir, a resolvable workflow, resolvable lanes and a ledger db."""
    root = tmp_path / "root"
    home = tmp_path / "home"
    run = home / "runs" / "authored-run-1"
    (root / "recipes" / "code-fix").mkdir(parents=True)
    for config_dir in (root / "config", home / "config", run / "config"):
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "agents.yaml").write_text(AUTHORED_AGENTS, encoding="utf-8")

    workflow = root / "recipes" / "code-fix" / "workflow.yaml"
    workflow.write_text(AUTHORED_WORKFLOW, encoding="utf-8")
    kickoff = tmp_path / "authored-kickoff.md"
    kickoff.write_text("# Kickoff\n\nFix the thing.\n", encoding="utf-8")

    db = home / "state.db"
    con = sqlite3.connect(db)
    try:
        con.execute("CREATE TABLE task_runs (id TEXT PRIMARY KEY, notes TEXT)")
        con.execute(
            "INSERT INTO task_runs (id, notes) VALUES (?, NULL)",
            ("authored-run-1",))
        con.commit()
    finally:
        con.close()

    (run / "run_profile.json").write_text(json.dumps({
        "recipe": "code-fix",
        "task_class": "code_fix",
        "kickoff_path": str(kickoff),
        "roots": {"home": str(home), "run_dir": str(run),
                  "target": str(root), "engine": str(root)},
    }), encoding="utf-8")

    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.setenv("MINI_ORK_RUN_DIR", str(run))
    monkeypatch.setenv("MINI_ORK_RUN_ID", "authored-run-1")
    monkeypatch.setenv("MINI_ORK_ROOT", str(root))
    monkeypatch.setenv("MINI_ORK_DB", str(db))
    monkeypatch.setenv("MINI_ORK_RECIPE", "code-fix")
    monkeypatch.setenv("MINI_ORK_WORKFLOW", str(workflow))
    monkeypatch.setenv("MO_AUTHORSHIP_SEPARATION", "1")
    for name in ("MINI_ORK_AGENTS", "MO_LANE_OVERRIDES", "MINI_ORK_KICKOFF"):
        monkeypatch.delenv(name, raising=False)
    return run


def _notes(db_path: str, run_id: str) -> str:
    con = sqlite3.connect(db_path, timeout=5.0)
    try:
        row = con.execute(
            "SELECT notes FROM task_runs WHERE id = ?", (run_id,)).fetchone()
    finally:
        con.close()
    return str(row[0] or "") if row else ""


def test_authored_evidence_is_materialised_sealed_and_attributed(authored_env):
    """Done When 1(a): one authored check, no kickoff section → sealed intact."""
    run = authored_env
    (run / "authored-evidence.md").write_text(AUTHORED_EVIDENCE, encoding="utf-8")

    execute._materialize_authored_independent_check(str(run))

    assert (run / "independent-checks.sha256").is_file()
    state, checks, reason = security_kickoff.load_independent_checks(str(run))
    assert state == security_kickoff.INDEPENDENT_INTACT, reason
    assert [path for path, _source in checks] == ["check_authored_repro.py"]
    assert (run / "independent-check-source").read_text(
        encoding="utf-8").strip() == "authored"


def test_a_materialised_kickoff_check_wins_over_the_authored_file(authored_env):
    """Done When 1(b): the human's section was already sealed → authored ignored."""
    run = authored_env
    security_kickoff.materialize_independent(
        security_kickoff.parse_independent(HUMAN_EVIDENCE), str(run))
    (run / "authored-evidence.md").write_text(AUTHORED_EVIDENCE, encoding="utf-8")

    execute._materialize_authored_independent_check(str(run))

    state, checks, reason = security_kickoff.load_independent_checks(str(run))
    assert state == security_kickoff.INDEPENDENT_INTACT, reason
    assert [path for path, _source in checks] == ["check_human.py"]
    source = run / "independent-check-source"
    if source.is_file():
        assert source.read_text(encoding="utf-8").strip() != "authored"


def test_a_separation_refusal_materialises_nothing(authored_env, monkeypatch, capsys):
    """Done When 1(c): the author shares the implementer's family → refuse."""
    from mini_ork.verify import authorship_separation

    def _refuse(*args, **kwargs):
        return (False, "author_family_is_implementer: x", {})

    monkeypatch.setattr(authorship_separation, "check_separation", _refuse)
    run = authored_env
    (run / "authored-evidence.md").write_text(AUTHORED_EVIDENCE, encoding="utf-8")

    execute._materialize_authored_independent_check(str(run))

    printed = "".join(capsys.readouterr())
    assert "[independent-check] authored check refused" in printed
    assert "author_family_is_implementer" in printed
    state, checks, _reason = security_kickoff.load_independent_checks(str(run))
    assert state == security_kickoff.INDEPENDENT_ABSENT
    assert checks == []
    assert not (run / "independent-check-source").exists()
    notes = _notes(os.environ["MINI_ORK_DB"], "authored-run-1")
    assert "author_family_is_implementer" in notes


def test_a_second_call_never_reopens_the_seal(authored_env):
    """Done When 1(d): a rewrite between rounds leaves the sealed check alone."""
    run = authored_env
    (run / "authored-evidence.md").write_text(AUTHORED_EVIDENCE, encoding="utf-8")
    execute._materialize_authored_independent_check(str(run))

    (run / "authored-evidence.md").write_text(
        AUTHORED_EVIDENCE.replace("check_authored_repro.py", "check_rewritten.py"),
        encoding="utf-8")
    execute._materialize_authored_independent_check(str(run))

    state, checks, reason = security_kickoff.load_independent_checks(str(run))
    assert state == security_kickoff.INDEPENDENT_INTACT, reason
    assert [path for path, _source in checks] == ["check_authored_repro.py"]


def test_authored_evidence_without_a_check_materialises_nothing(authored_env):
    """Done When 1: an author that wrote no check is a no-op, not an error."""
    run = authored_env
    (run / "authored-evidence.md").write_text(
        "# Authored evidence\n\nNo reproducible behaviour; no check written.\n",
        encoding="utf-8")

    execute._materialize_authored_independent_check(str(run))

    state, checks, _reason = security_kickoff.load_independent_checks(str(run))
    assert state == security_kickoff.INDEPENDENT_ABSENT
    assert checks == []
    assert not (run / "independent-check-source").exists()


def test_a_late_authored_file_is_not_sealed_after_the_window_closes(authored_env):
    """F1: the window closes at the FIRST implementer dispatch, even with no
    evidence file. The run dir is the implementer's edit surface, so a revise
    round that writes ``authored-evidence.md`` must not get it sealed."""
    run = authored_env

    # First implementer dispatch: the author wrote nothing.
    execute._materialize_authored_independent_check(str(run))
    assert not (run / "independent-checks.sha256").exists()

    # A later round (or the implementer itself) writes the file.
    (run / "authored-evidence.md").write_text(AUTHORED_EVIDENCE, encoding="utf-8")
    execute._materialize_authored_independent_check(str(run))

    assert not (run / "independent-checks.sha256").exists()
    state, checks, _reason = security_kickoff.load_independent_checks(str(run))
    assert state == security_kickoff.INDEPENDENT_ABSENT
    assert checks == []
    assert not (run / "independent-check-source").exists()


def test_deleting_the_manifest_does_not_reseal_an_edited_check(authored_env):
    """F1: an edited check plus a deleted manifest and a rewritten evidence
    file must not be laundered back into an intact seal by a revise round."""
    run = authored_env
    (run / "authored-evidence.md").write_text(AUTHORED_EVIDENCE, encoding="utf-8")
    execute._materialize_authored_independent_check(str(run))
    state, _checks, reason = security_kickoff.load_independent_checks(str(run))
    assert state == security_kickoff.INDEPENDENT_INTACT, reason

    # Tampering: edit the sealed check, delete the manifest, rewrite the
    # evidence to a vacuous check.
    (run / "independent-checks" / "check_authored_repro.py").write_text(
        "def test_repro():\n    assert True\n", encoding="utf-8")
    (run / "independent-checks.sha256").unlink()
    (run / "authored-evidence.md").write_text(
        AUTHORED_EVIDENCE.replace(
            AUTHORED_SOURCE.rstrip("\n"),
            "def test_repro():\n    assert True\n"),
        encoding="utf-8")

    execute._materialize_authored_independent_check(str(run))

    assert not (run / "independent-checks.sha256").exists()
    state, _checks, reason = security_kickoff.load_independent_checks(str(run))
    assert state == security_kickoff.INDEPENDENT_EDITED, reason


class _FakeTerms:
    """Stands in for the certify terms; the terms are not what this measures."""

    def mode(self, environ=None):
        return "shadow"

    def evaluate(self, **kwargs):
        return {
            "mode": "shadow", "status": "ok", "reason": "probe",
            "poc_file": kwargs.get("poc_file"), "relations": None,
            "differential": None, "verdict": None, "vetoed_by": [],
            "would_block": False,
        }

    def poc_from_replay(self, replay, cwd):
        return ("from buggy import add\n\n\ndef test_impl():\n"
                "    assert add(1, 2) == 3\n", "tests/unit/test_impl.py", "")


def test_the_certify_record_carries_the_authored_provenance(authored_env, monkeypatch):
    """Done When 1(e): `_record_certify` records `poc_author: "authored"`."""
    run = authored_env
    (run / "authored-evidence.md").write_text(AUTHORED_EVIDENCE, encoding="utf-8")
    execute._materialize_authored_independent_check(str(run))

    verifier = _load_verifier()
    monkeypatch.setattr(
        verifier, "_attach_git_worktree_base", lambda ref="": str(run.parents[1]))
    monkeypatch.setattr(verifier, "_detach_git_worktree", lambda wt: None)
    monkeypatch.setattr(verifier, "_codefix_terms", _FakeTerms())

    verifier._record_certify({"results": []})

    record = json.loads(Path(verifier.CERTIFY_REPORT).read_text(encoding="utf-8"))
    assert record.get("poc_author") == "authored"


def test_the_certify_record_carries_the_kickoff_provenance(authored_env, monkeypatch):
    """Done When 4: a kickoff-authored check records `poc_author: "kickoff"`."""
    run = authored_env
    security_kickoff.materialize_independent(
        security_kickoff.parse_independent(HUMAN_EVIDENCE), str(run))
    (run / "independent-check-source").write_text("kickoff\n", encoding="utf-8")

    verifier = _load_verifier()
    monkeypatch.setattr(
        verifier, "_attach_git_worktree_base", lambda ref="": str(run.parents[1]))
    monkeypatch.setattr(verifier, "_detach_git_worktree", lambda wt: None)
    monkeypatch.setattr(verifier, "_codefix_terms", _FakeTerms())

    verifier._record_certify({"results": []})

    record = json.loads(Path(verifier.CERTIFY_REPORT).read_text(encoding="utf-8"))
    assert record.get("poc_author") == "kickoff"


def test_an_independent_check_without_a_source_records_unknown(
        authored_env, monkeypatch):
    """Contract 4: with an independent check but no source file → ``unknown``."""
    run = authored_env
    security_kickoff.materialize_independent(
        security_kickoff.parse_independent(HUMAN_EVIDENCE), str(run))
    assert not (run / "independent-check-source").exists()

    verifier = _load_verifier()
    monkeypatch.setattr(
        verifier, "_attach_git_worktree_base", lambda ref="": str(run.parents[1]))
    monkeypatch.setattr(verifier, "_detach_git_worktree", lambda wt: None)
    monkeypatch.setattr(verifier, "_codefix_terms", _FakeTerms())

    verifier._record_certify({"results": []})

    record = json.loads(Path(verifier.CERTIFY_REPORT).read_text(encoding="utf-8"))
    assert record.get("poc_author") == "unknown"


def test_a_replay_poc_records_no_poc_author(authored_env, monkeypatch):
    """Contract 4: ``poc_author`` describes the INDEPENDENT check, so a
    replay-derived PoC records none even when a source file is on disk."""
    run = authored_env
    (run / "independent-check-source").write_text("authored\n", encoding="utf-8")

    verifier = _load_verifier()
    monkeypatch.setattr(
        verifier, "_attach_git_worktree_base", lambda ref="": str(run.parents[1]))
    monkeypatch.setattr(verifier, "_detach_git_worktree", lambda wt: None)
    monkeypatch.setattr(verifier, "_codefix_terms", _FakeTerms())

    verifier._record_certify({"results": []})

    record = json.loads(Path(verifier.CERTIFY_REPORT).read_text(encoding="utf-8"))
    assert "poc_author" not in record


# ── the recipe's author node ─────────────────────────────────────────────────


def test_codefix_workflow_declares_the_author_node_upstream_of_the_implementer():
    """Done When 3: the node exists, upstream of the implementer, off `worker`,
    and the workflow still validates against the shared schema."""
    path = REPO_ROOT / "recipes" / "code-fix" / "workflow.yaml"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    nodes = {node.get("name"): node for node in document.get("nodes") or []}
    author = nodes.get("independent_check_author")
    assert author is not None, "no independent_check_author node in code-fix"
    assert author.get("type") == "researcher"
    assert author.get("model_lane") != "worker"
    assert author.get("dispatch_mode") == "serial"

    edges = document.get("edges") or []
    def _edge(source, target):
        return [edge for edge in edges
                if edge.get("from") == source and edge.get("to") == target]

    assert any(edge.get("edge_type") == "depends_on"
               for edge in _edge("planner", "independent_check_author"))
    assert any(edge.get("edge_type") == "depends_on"
               for edge in _edge("independent_check_author", "implementer"))
    assert _edge("planner", "implementer"), "the planner -> implementer edge is gone"

    schema = json.loads(
        (REPO_ROOT / "schemas" / "workflow.schema.json").read_text(encoding="utf-8"))
    jsonschema.validate(document, schema)
