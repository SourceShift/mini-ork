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
import subprocess
from pathlib import Path

import mini_ork
import pytest

from mini_ork.certify import codefix_terms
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
