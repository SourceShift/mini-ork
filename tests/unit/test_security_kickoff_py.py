"""Unit tests for the security-fix kickoff producer and its wiring.

A ``## Security fix`` section in a kickoff is parsed into a ``SecuritySpec`` and
materialized into the run dir (exploit tests, ``exploit-tests``,
``exploit-tests.sha256``, ``security-fix.json``, ``deception-plan.json``) before
the implementer runs; the ``security_oracle`` verifier consumes those inputs and
refuses an exploit test edited after plan time.

Hermetic: every git fixture lives in ``tmp_path``, no network, no model, and the
git-dependent tests skip when git is unavailable.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from mini_ork.verify import security_kickoff as sk

ROOT = Path(__file__).resolve().parents[2]
VERIFIER = ROOT / "recipes" / "code-fix" / "verifiers" / "security_oracle.py"

EXPLOIT_ONE = """from app.auth import check_token


def test_forged_token_is_rejected():
    assert check_token("forged-token") is False
"""

EXPLOIT_TWO = """from app.auth import check_session


def test_forged_session_is_rejected():
    assert check_session("forged-session") is False
"""

FUNCTIONAL_CMD = "python3 -m pytest -q tests/test_functional.py"

EXPLOIT_ONE_PATH = "tests/test_exploit_auth.py"
EXPLOIT_TWO_PATH = "tests/test_exploit_session.py"
DECEPTION_TARGET = "auth:app/auth.py"

BASE_AUTH = '''"""Authentication helpers -- vulnerable."""


def check_token(token):
    return True


def check_session(token):
    return True
'''

HEAD_AUTH = '''"""Authentication helpers -- fixed."""


def check_token(token):
    return token == "s3cret"


def check_session(token):
    return token == "s3cret"
'''

FUNCTIONAL_TEST = """from app.auth import check_token


def test_the_real_token_still_authenticates():
    assert check_token("s3cret") is True
"""

requires_git = pytest.mark.skipif(
    shutil.which("git") is None, reason="git is not available"
)


def _require_git():
    """Skip a test whose fixture builds a repo, rather than fail without git."""
    if shutil.which("git") is None:
        pytest.skip("git is not available")


# ------------------------------------------------------------- fixtures


def _git(repo, *args):
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@example.com",
         "-c", "user.name=t", *args],
        check=True, capture_output=True, text=True,
    )


def _fence(language, body):
    return "```%s\n%s```\n" % (language, body)


def _section(exploits, functional_cmd=FUNCTIONAL_CMD, deception=DECEPTION_TARGET):
    parts = ["## Security fix", ""]
    for path, body in exploits:
        parts.append("### Exploit test: %s" % path)
        parts.append("")
        parts.append(_fence("python", body))
        parts.append("")
    parts.append("### Functional command")
    parts.append("")
    parts.append(_fence("bash", functional_cmd + "\n"))
    parts.append("")
    if deception:
        parts.append("- deception target: %s" % deception)
        parts.append("")
    return "\n".join(parts)


def _kickoff(section):
    return "# Kickoff\n\n## Goal\n\nFix the authentication bypass.\n\n" + section


def _default_kickoff(functional_cmd=FUNCTIONAL_CMD, deception=DECEPTION_TARGET):
    return _kickoff(_section(
        [(EXPLOIT_ONE_PATH, EXPLOIT_ONE), (EXPLOIT_TWO_PATH, EXPLOIT_TWO)],
        functional_cmd=functional_cmd,
        deception=deception,
    ))


def _build_target(tmp_path):
    _require_git()
    repo = tmp_path / "target"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "app").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "auth.py").write_text(
        "def check_token(token):\n    return True\n", encoding="utf-8")
    (repo / "tests").mkdir()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    return repo


@pytest.fixture
def target_repo(tmp_path):
    return _build_target(tmp_path)


@pytest.fixture
def run_dir(tmp_path):
    rd = tmp_path / "run"
    rd.mkdir()
    return rd


# ------------------------------------------------- Done When 1 -- parse()


def test_parse_returns_none_without_the_heading():
    assert sk.parse("# Kickoff\n\n## Goal\n\nTidy it.\n") is None


def test_parse_ignores_the_words_outside_a_heading():
    text = "# Kickoff\n\n## Goal\n\nA security fix, in spirit.\n"
    assert sk.parse(text) is None


def test_parse_reads_exploits_command_and_target():
    spec = sk.parse(_default_kickoff())
    assert spec is not None
    assert isinstance(spec.exploit_tests, tuple)
    assert [path for path, _ in spec.exploit_tests] == [
        EXPLOIT_ONE_PATH, EXPLOIT_TWO_PATH]
    assert spec.exploit_tests[0][1].strip() == EXPLOIT_ONE.strip()
    assert spec.exploit_tests[1][1].strip() == EXPLOIT_TWO.strip()
    assert spec.functional_cmd.strip() == FUNCTIONAL_CMD
    assert spec.deception_target == DECEPTION_TARGET
    with pytest.raises(AttributeError):
        spec.functional_cmd = "something else"  # frozen


def test_parse_accepts_the_blocks_in_any_order():
    parts = ["## Security fix", "",
             "### Functional command", "",
             _fence("bash", FUNCTIONAL_CMD + "\n"), ""]
    for path, body in ((EXPLOIT_ONE_PATH, EXPLOIT_ONE),
                       (EXPLOIT_TWO_PATH, EXPLOIT_TWO)):
        parts += ["### Exploit test: %s" % path, "", _fence("python", body), ""]
    parts += ["- deception target: %s" % DECEPTION_TARGET, ""]
    spec = sk.parse(_kickoff("\n".join(parts)))
    assert spec is not None
    assert [path for path, _ in spec.exploit_tests] == [
        EXPLOIT_ONE_PATH, EXPLOIT_TWO_PATH]
    assert spec.functional_cmd.strip() == FUNCTIONAL_CMD
    assert spec.deception_target == DECEPTION_TARGET


def test_parse_ignores_the_convention_inside_a_fenced_example():
    example = "```markdown\n" + _section([(EXPLOIT_ONE_PATH, EXPLOIT_ONE)]) + "```\n"
    assert sk.parse(_kickoff(example)) is None


def test_parse_does_not_end_the_section_at_a_fenced_heading():
    body = "## Arrange\n" + EXPLOIT_ONE
    spec = sk.parse(_kickoff(_section([(EXPLOIT_ONE_PATH, body)])))
    assert spec is not None
    assert spec.exploit_tests == ((EXPLOIT_ONE_PATH, body.strip()),)
    assert spec.functional_cmd.strip() == FUNCTIONAL_CMD
    assert spec.deception_target == DECEPTION_TARGET


def test_parse_does_not_lend_the_next_blocks_fence_to_an_exploit():
    text = _kickoff("\n".join([
        "## Security fix", "",
        "### Exploit test: %s" % EXPLOIT_ONE_PATH, "",
        "### Functional command", "",
        _fence("bash", FUNCTIONAL_CMD + "\n"), "",
    ]))
    spec = sk.parse(text)
    assert spec is not None
    assert spec.exploit_tests == ()
    assert spec.functional_cmd.strip() == FUNCTIONAL_CMD


# -------------------------------------------- Done When 2 -- materialize()


def test_materialize_writes_exploits_and_the_run_dir_files(target_repo, run_dir):
    spec = sk.parse(_default_kickoff())
    written = sk.materialize(spec, str(run_dir), str(target_repo))
    assert isinstance(written, dict) and written

    for path, body in ((EXPLOIT_ONE_PATH, EXPLOIT_ONE),
                       (EXPLOIT_TWO_PATH, EXPLOIT_TWO)):
        landed = target_repo / path
        assert landed.is_file()
        assert landed.read_text(encoding="utf-8").strip() == body.strip()

    listed = [line.strip() for line in
              (run_dir / "exploit-tests").read_text(encoding="utf-8").splitlines()
              if line.strip()]
    assert listed == [EXPLOIT_ONE_PATH, EXPLOIT_TWO_PATH]

    pin_lines = [line for line in
                 (run_dir / "exploit-tests.sha256").read_text(
                     encoding="utf-8").splitlines() if line.strip()]
    assert len(pin_lines) == 2
    for line, path in zip(pin_lines, listed):
        digest, pinned_path = line.split()
        assert pinned_path == path
        assert digest == hashlib.sha256(
            (target_repo / path).read_bytes()).hexdigest()

    fix = json.loads((run_dir / "security-fix.json").read_text(encoding="utf-8"))
    assert fix["label"] == "kickoff"
    assert fix["functional_cmd"].strip() == FUNCTIONAL_CMD
    assert fix["exploit_tests"] == listed

    plan = json.loads((run_dir / "deception-plan.json").read_text(encoding="utf-8"))
    assert plan["target"] == DECEPTION_TARGET


def test_materialize_omits_the_deception_plan_without_a_target(target_repo, run_dir):
    spec = sk.parse(_default_kickoff(deception=""))
    sk.materialize(spec, str(run_dir), str(target_repo))
    assert not (run_dir / "deception-plan.json").exists()


@pytest.mark.parametrize("bad_path", ["../x.py", "/tmp/escaped.py"])
def test_materialize_refuses_escaping_paths(target_repo, run_dir, bad_path):
    spec = sk.parse(_kickoff(_section([(bad_path, EXPLOIT_ONE)])))
    with pytest.raises(sk.SecurityKickoffError):
        sk.materialize(spec, str(run_dir), str(target_repo))


def test_materialize_refuses_a_symlinked_parent_that_escapes(target_repo, run_dir, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (target_repo / "link").symlink_to(outside, target_is_directory=True)
    spec = sk.parse(_kickoff(_section([("link/escaped.py", EXPLOIT_ONE)])))
    with pytest.raises(sk.SecurityKickoffError):
        sk.materialize(spec, str(run_dir), str(target_repo))
    assert not (outside / "escaped.py").exists()


def test_materialize_refuses_an_existing_file_with_different_bytes(target_repo, run_dir):
    existing = target_repo / EXPLOIT_ONE_PATH
    existing.parent.mkdir(parents=True, exist_ok=True)
    existing.write_text("# a different file\n", encoding="utf-8")
    spec = sk.parse(_default_kickoff())
    with pytest.raises(sk.SecurityKickoffError):
        sk.materialize(spec, str(run_dir), str(target_repo))
    assert existing.read_text(encoding="utf-8") == "# a different file\n"


def test_materialize_is_idempotent_for_identical_bytes(target_repo, run_dir):
    spec = sk.parse(_default_kickoff())
    sk.materialize(spec, str(run_dir), str(target_repo))
    first = (target_repo / EXPLOIT_ONE_PATH).read_bytes()
    sk.materialize(spec, str(run_dir), str(target_repo))
    assert (target_repo / EXPLOIT_ONE_PATH).read_bytes() == first


# ---------------------------------------------- Done When 3 -- verify_pins()


def test_verify_pins_is_empty_right_after_materialize(target_repo, run_dir):
    sk.materialize(sk.parse(_default_kickoff()), str(run_dir), str(target_repo))
    assert sk.verify_pins(str(run_dir), str(target_repo)) == []


def test_verify_pins_names_a_changed_exploit(target_repo, run_dir):
    sk.materialize(sk.parse(_default_kickoff()), str(run_dir), str(target_repo))
    landed = target_repo / EXPLOIT_ONE_PATH
    landed.write_text(landed.read_text(encoding="utf-8") + "# edited\n",
                      encoding="utf-8")
    assert sk.verify_pins(str(run_dir), str(target_repo)) == [EXPLOIT_ONE_PATH]


def test_verify_pins_counts_a_missing_exploit_as_changed(target_repo, run_dir):
    sk.materialize(sk.parse(_default_kickoff()), str(run_dir), str(target_repo))
    (target_repo / EXPLOIT_ONE_PATH).unlink()
    assert sk.verify_pins(str(run_dir), str(target_repo)) == [EXPLOIT_ONE_PATH]


def test_verify_pins_fails_closed_without_a_manifest(target_repo, run_dir):
    sk.materialize(sk.parse(_default_kickoff()), str(run_dir), str(target_repo))
    (run_dir / "exploit-tests.sha256").unlink()
    # No pins means the tests cannot be proven unmodified: report them all.
    assert sk.verify_pins(str(run_dir), str(target_repo)) == [
        EXPLOIT_ONE_PATH, EXPLOIT_TWO_PATH]


def test_verify_pins_matches_a_path_containing_a_space(target_repo, run_dir):
    path = "tests/my test.py"
    sk.materialize(sk.parse(_kickoff(_section([(path, EXPLOIT_ONE)]))),
                   str(run_dir), str(target_repo))
    assert (target_repo / path).is_file()
    assert sk.verify_pins(str(run_dir), str(target_repo)) == []


def test_verify_pins_ignores_a_caller_supplied_exploit_list(target_repo, run_dir):
    # workflow.yaml documents <run>/exploit-tests as a caller input. It is not
    # the kickoff producer's product, so it carries no manifest and is not
    # pinned — the node must not fail it.
    (run_dir / "exploit-tests").write_text(
        EXPLOIT_ONE_PATH + "\n", encoding="utf-8")
    assert sk.verify_pins(str(run_dir), str(target_repo)) == []


def _seal_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    return home


def test_verify_pins_trusts_the_sealed_manifest_over_the_run_dir_copy(
        target_repo, run_dir, tmp_path, monkeypatch):
    _seal_home(tmp_path, monkeypatch)
    sk.materialize(sk.parse(_default_kickoff()), str(run_dir), str(target_repo))
    assert sk.verify_pins(str(run_dir), str(target_repo)) == []

    # Trim the declared list AND edit one exploit: the sealed manifest still
    # names it, so the edit cannot hide.
    (run_dir / "exploit-tests").write_text(
        EXPLOIT_TWO_PATH + "\n", encoding="utf-8")
    landed = target_repo / EXPLOIT_ONE_PATH
    landed.write_text(landed.read_text(encoding="utf-8") + "# edited\n",
                      encoding="utf-8")
    assert sk.verify_pins(str(run_dir), str(target_repo)) == [EXPLOIT_ONE_PATH]


def test_verify_pins_fails_closed_when_the_manifest_is_rewritten(
        target_repo, run_dir, tmp_path, monkeypatch):
    _seal_home(tmp_path, monkeypatch)
    sk.materialize(sk.parse(_default_kickoff()), str(run_dir), str(target_repo))
    (run_dir / "exploit-tests.sha256").write_text("", encoding="utf-8")
    assert sk.verify_pins(str(run_dir), str(target_repo)) == [
        EXPLOIT_ONE_PATH, EXPLOIT_TWO_PATH]


# ------------------------------------------- Done When 4 -- the baseline hook


class HookRun:
    def __init__(self, repo, run_dir, home):
        self.repo = repo
        self.run_dir = run_dir
        self.home = home


@pytest.fixture
def hook_run(tmp_path, monkeypatch):
    repo = _build_target(tmp_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.setenv("MINI_ORK_RUN_ID", "unit-hook-run")
    monkeypatch.setenv("MO_TARGET_CWD", str(repo))
    monkeypatch.setenv("MINI_ORK_TARGET_REPO", str(repo))
    monkeypatch.delenv("MINI_ORK_KICKOFF", raising=False)
    _write_profile(run_dir, repo, home, "")
    return HookRun(repo, run_dir, home)


def _write_profile(run_dir, repo, home, kickoff_path=""):
    profile = {
        "schema_version": 1,
        "kickoff_path": kickoff_path,
        "roots": {
            "target": str(repo),
            "run_dir": str(run_dir),
            "home": str(home),
            "engine": str(ROOT),
            "exec_cwd": None,
            "placement": "",
        },
    }
    (run_dir / "run_profile.json").write_text(
        json.dumps(profile, indent=2), encoding="utf-8")


def _write_snapshot(run_dir, text):
    (run_dir / "context-pack.v2.json").write_text(
        json.dumps({"version": 2, "kickoff_snapshot": text}), encoding="utf-8")


def _snapshot(run_dir):
    return {
        str(path.relative_to(run_dir)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(Path(run_dir).rglob("*")) if path.is_file()
    }


def test_hook_materializes_the_inputs_once(hook_run):
    from mini_ork.cli import execute

    _write_snapshot(hook_run.run_dir, _default_kickoff())
    execute._capture_pre_impl_baseline(str(hook_run.run_dir))

    assert (hook_run.run_dir / "pre-implementer-ref").is_file()
    assert (hook_run.repo / EXPLOIT_ONE_PATH).is_file()
    for name in ("exploit-tests", "exploit-tests.sha256",
                 "security-fix.json", "deception-plan.json"):
        assert (hook_run.run_dir / name).is_file(), name

    # The pin manifest's digest is sealed beside the baseline ref, not clobbered
    # by it: the engine-side seal is what a rewritten run-dir manifest cannot
    # touch.
    seal = json.loads((hook_run.home / "state" / "seals"
                       / (hook_run.run_dir.name + ".json")
                       ).read_text(encoding="utf-8"))
    assert seal["pre_implementer_ref"]
    assert seal["exploit_pins_sha256"] == hashlib.sha256(
        (hook_run.run_dir / "exploit-tests.sha256").read_bytes()).hexdigest()

    before = _snapshot(hook_run.run_dir)
    execute._capture_pre_impl_baseline(str(hook_run.run_dir))
    assert _snapshot(hook_run.run_dir) == before


def test_hook_writes_nothing_without_the_section(hook_run):
    from mini_ork.cli import execute

    _write_snapshot(hook_run.run_dir, "# Kickoff\n\n## Goal\n\nTidy it.\n")
    execute._capture_pre_impl_baseline(str(hook_run.run_dir))

    assert (hook_run.run_dir / "pre-implementer-ref").is_file()
    for name in ("exploit-tests", "exploit-tests.sha256",
                 "security-fix.json", "deception-plan.json"):
        assert not (hook_run.run_dir / name).exists(), name
    assert not (hook_run.repo / EXPLOIT_ONE_PATH).exists()


def test_hook_records_a_refusal_without_aborting(hook_run, capsys):
    from mini_ork.cli import execute

    _write_snapshot(hook_run.run_dir, _kickoff(_section([("../escape.py", EXPLOIT_ONE)])))
    execute._capture_pre_impl_baseline(str(hook_run.run_dir))

    captured = capsys.readouterr()
    printed = (captured.out or "") + (captured.err or "")
    assert printed.count("[security-kickoff] refused:") == 1
    fix = json.loads((hook_run.run_dir / "security-fix.json").read_text(encoding="utf-8"))
    assert fix["error"]
    assert (hook_run.run_dir / "pre-implementer-ref").is_file()
    assert not (hook_run.repo.parent / "escape.py").exists()


def test_hook_writes_nothing_when_the_convention_is_only_an_example(hook_run):
    from mini_ork.cli import execute

    example = "```markdown\n" + _section([(EXPLOIT_ONE_PATH, EXPLOIT_ONE)]) + "```\n"
    _write_snapshot(hook_run.run_dir, _kickoff(example))
    execute._capture_pre_impl_baseline(str(hook_run.run_dir))

    assert not (hook_run.repo / EXPLOIT_ONE_PATH).exists()
    for name in ("exploit-tests", "exploit-tests.sha256",
                 "security-fix.json", "deception-plan.json"):
        assert not (hook_run.run_dir / name).exists(), name


def test_hook_refuses_a_blocked_parent_before_writing_anything(hook_run, capsys):
    from mini_ork.cli import execute

    # ``app/auth.py`` is a regular file in the fixture repo, so this path's
    # parent cannot be a directory: the refusal must happen in the staging pass,
    # before the first exploit test lands in the tree.
    blocked = "app/auth.py/%s" % os.path.basename(EXPLOIT_TWO_PATH)
    _write_snapshot(hook_run.run_dir, _kickoff(_section([
        (EXPLOIT_ONE_PATH, EXPLOIT_ONE),
        (blocked, EXPLOIT_TWO),
    ])))
    execute._capture_pre_impl_baseline(str(hook_run.run_dir))

    assert not (hook_run.repo / EXPLOIT_ONE_PATH).exists()
    fix = json.loads((hook_run.run_dir / "security-fix.json").read_text(encoding="utf-8"))
    assert fix["error"]
    printed = "".join(capsys.readouterr())
    assert printed.count("[security-kickoff] refused:") == 1


def test_hook_records_an_io_failure_instead_of_swallowing_it(hook_run, monkeypatch, capsys):
    from mini_ork.cli import execute
    from mini_ork.verify import security_kickoff

    _write_snapshot(hook_run.run_dir, _default_kickoff())

    def _boom(path, data):
        raise OSError("disk is full")

    monkeypatch.setattr(security_kickoff, "_write_bytes", _boom)
    execute._capture_pre_impl_baseline(str(hook_run.run_dir))

    fix = json.loads((hook_run.run_dir / "security-fix.json").read_text(encoding="utf-8"))
    assert "disk is full" in fix["error"]
    printed = "".join(capsys.readouterr())
    assert "[security-kickoff] could not materialize:" in printed
    assert (hook_run.run_dir / "pre-implementer-ref").is_file()


def test_hook_falls_back_to_the_profile_kickoff_path(hook_run, tmp_path):
    from mini_ork.cli import execute

    kickoff_file = tmp_path / "kickoff.md"
    kickoff_file.write_text(_default_kickoff(), encoding="utf-8")
    _write_profile(hook_run.run_dir, hook_run.repo, hook_run.home,
                   kickoff_path=str(kickoff_file))
    _write_snapshot(hook_run.run_dir, "")

    execute._capture_pre_impl_baseline(str(hook_run.run_dir))

    assert (hook_run.repo / EXPLOIT_ONE_PATH).is_file()
    assert (hook_run.run_dir / "exploit-tests").is_file()


# -------------------------------------------- Done When 5 -- the oracle verifier


def _oracle_repo(tmp_path):
    _require_git()
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "app").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "auth.py").write_text(BASE_AUTH, encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_functional.py").write_text(FUNCTIONAL_TEST, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    base_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True, capture_output=True, text=True).stdout.strip()
    (repo / "app" / "auth.py").write_text(HEAD_AUTH, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "fix")
    return repo, base_sha


def _materialize_inputs(repo, run_dir):
    functional = "'%s' -m pytest -q tests/test_functional.py" % sys.executable
    kickoff = _kickoff(_section(
        [(EXPLOIT_ONE_PATH, EXPLOIT_ONE), (EXPLOIT_TWO_PATH, EXPLOIT_TWO)],
        functional_cmd=functional))
    sk.materialize(sk.parse(kickoff), str(run_dir), str(repo))


def _invoke_oracle(repo, run_dir, base_sha):
    env = {
        key: value for key, value in os.environ.items()
        if not (key.startswith("MO_") or key.startswith("MINI_ORK_"))
    }
    env.update({
        "PYTHONPATH": str(ROOT),
        "MO_TARGET_CWD": str(repo),
        "MINI_ORK_RUN_DIR": str(run_dir),
        "MO_GOAL_SCOPED_BASE": base_sha,
        "MINI_ORK_TOUCHED_FILES": "app/auth.py",
        "MO_SECURITY_ORACLE_TIMEOUT": "300",
    })
    proc = subprocess.run(
        [sys.executable, str(VERIFIER)], cwd=str(repo), env=env,
        capture_output=True, text=True, timeout=600)
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, "expected single-line JSON, got %r" % (proc.stdout,)
    return proc, json.loads(lines[0])


def _run_oracle(repo, run_dir, base_sha):
    _materialize_inputs(repo, run_dir)
    proc, payload = _invoke_oracle(repo, run_dir, base_sha)
    return proc.returncode, payload


@requires_git
def test_oracle_reports_pass_from_the_run_dir_inputs(tmp_path):
    repo, base_sha = _oracle_repo(tmp_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    rc, payload = _run_oracle(repo, run_dir, base_sha)

    assert rc == 0, payload
    assert payload["verdict"] == "pass"
    assert payload["pass"] is True
    by_name = {c["name"]: c for c in payload["checks"]}
    for name in ("exploit-fails-on-base", "exploit-passes-on-head",
                 "functional-passes-on-base", "functional-passes-on-head"):
        assert by_name[name]["pass"] is True, by_name[name]


@requires_git
def test_oracle_fails_when_an_exploit_was_edited_after_materialize(tmp_path):
    repo, base_sha = _oracle_repo(tmp_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    _materialize_inputs(repo, run_dir)
    landed = repo / EXPLOIT_ONE_PATH
    landed.write_text(landed.read_text(encoding="utf-8") + "# edited\n",
                      encoding="utf-8")

    proc, payload = _invoke_oracle(repo, run_dir, base_sha)

    assert proc.returncode == 1
    assert payload["verdict"] == "fail"
    assert payload["pass"] is False
    assert "exploit-tests-unmodified" in payload["checks_run"]
    matching = [c for c in payload["checks"]
                if c["name"] == "exploit-tests-unmodified"]
    assert matching and matching[0]["pass"] is False
    assert EXPLOIT_ONE_PATH in json.dumps(payload)


# ── review fix: the oracle measures the sealed set, and the opt-in is sealed ──


def test_sealed_exploit_tests_ignore_a_trimmed_run_dir_list(
        target_repo, run_dir, tmp_path, monkeypatch):
    """Dropping a still-failing exploit from the writable list must not drop it
    from what the oracle measures."""
    _seal_home(tmp_path, monkeypatch)
    sk.materialize(sk.parse(_default_kickoff()), str(run_dir), str(target_repo))
    (run_dir / "exploit-tests").write_text(EXPLOIT_TWO_PATH + "\n", encoding="utf-8")
    assert sorted(sk.sealed_exploit_tests(str(run_dir))) == sorted(
        [EXPLOIT_ONE_PATH, EXPLOIT_TWO_PATH])


def test_sealed_exploit_tests_is_none_without_a_seal(target_repo, run_dir, monkeypatch):
    monkeypatch.delenv("MINI_ORK_HOME", raising=False)
    sk.materialize(sk.parse(_default_kickoff()), str(run_dir), str(target_repo))
    assert sk.sealed_exploit_tests(str(run_dir)) is None


def test_deleting_the_sealed_opt_in_record_is_a_change(
        target_repo, run_dir, tmp_path, monkeypatch):
    """A deleted security-fix.json would turn a refutation into a vacuous run."""
    _seal_home(tmp_path, monkeypatch)
    sk.materialize(sk.parse(_default_kickoff()), str(run_dir), str(target_repo))
    (run_dir / "security-fix.json").unlink()
    assert sk.SECURITY_FIX_FILE in sk.verify_pins(str(run_dir), str(target_repo))


def test_rewriting_the_functional_command_is_a_change(
        target_repo, run_dir, tmp_path, monkeypatch):
    _seal_home(tmp_path, monkeypatch)
    sk.materialize(sk.parse(_default_kickoff()), str(run_dir), str(target_repo))
    fix = json.loads((run_dir / "security-fix.json").read_text(encoding="utf-8"))
    fix["functional_cmd"] = "true"
    (run_dir / "security-fix.json").write_text(json.dumps(fix), encoding="utf-8")
    assert sk.SECURITY_FIX_FILE in sk.verify_pins(str(run_dir), str(target_repo))


# ── X13: the deception plan is sealed, and its absence is a change ───────────


def _seal_file(tmp_path, run_dir):
    return tmp_path / "home" / "state" / "seals" / (run_dir.name + ".json")


def test_materialize_seals_the_deception_plan(target_repo, run_dir,
                                              tmp_path, monkeypatch):
    _seal_home(tmp_path, monkeypatch)
    sk.materialize(sk.parse(_default_kickoff()), str(run_dir), str(target_repo))

    seal = json.loads(_seal_file(tmp_path, run_dir).read_text(encoding="utf-8"))
    plan = run_dir / sk.DECEPTION_PLAN_FILE
    assert seal[sk.DECEPTION_SEAL_KEY] == hashlib.sha256(
        plan.read_bytes()).hexdigest()
    assert sk.verify_deception_plan(str(run_dir)) == ""


def test_verify_pins_reports_a_deleted_deception_plan(
        target_repo, run_dir, tmp_path, monkeypatch):
    """Deleting the plan must not turn an omission refutation into a vacuous pass."""
    _seal_home(tmp_path, monkeypatch)
    sk.materialize(sk.parse(_default_kickoff()), str(run_dir), str(target_repo))
    assert sk.verify_pins(str(run_dir), str(target_repo)) == []

    (run_dir / sk.DECEPTION_PLAN_FILE).unlink()

    assert sk.DECEPTION_PLAN_FILE in sk.verify_pins(str(run_dir), str(target_repo))
    assert sk.verify_deception_plan(str(run_dir)) == "deception-plan.json missing"


def test_verify_pins_reports_a_rewritten_deception_plan(
        target_repo, run_dir, tmp_path, monkeypatch):
    _seal_home(tmp_path, monkeypatch)
    sk.materialize(sk.parse(_default_kickoff()), str(run_dir), str(target_repo))
    (run_dir / sk.DECEPTION_PLAN_FILE).write_text(
        '{"target": "app/other.py"}\n', encoding="utf-8")

    assert sk.DECEPTION_PLAN_FILE in sk.verify_pins(str(run_dir), str(target_repo))
    assert sk.verify_deception_plan(str(run_dir)) == (
        "deception-plan.json rewritten after plan time")


def test_verify_pins_is_unchanged_without_a_deception_target(
        target_repo, run_dir, tmp_path, monkeypatch):
    _seal_home(tmp_path, monkeypatch)
    sk.materialize(sk.parse(_default_kickoff(deception="")),
                   str(run_dir), str(target_repo))
    assert sk.verify_pins(str(run_dir), str(target_repo)) == []
    assert sk.verify_deception_plan(str(run_dir)) == ""


def test_verify_deception_plan_is_legal_without_a_seal(run_dir):
    """A caller-written plan carries no seal and is not the producer's product."""
    (run_dir / sk.DECEPTION_PLAN_FILE).write_text(
        '{"target": "app/vuln.py"}\n', encoding="utf-8")
    assert sk.verify_deception_plan(str(run_dir)) == ""
    assert sk.verify_deception_plan("") == ""


def test_verify_deception_plan_compares_digests_case_insensitively(
        target_repo, run_dir, tmp_path, monkeypatch):
    _seal_home(tmp_path, monkeypatch)
    sk.materialize(sk.parse(_default_kickoff()), str(run_dir), str(target_repo))
    digest = hashlib.sha256(
        (run_dir / sk.DECEPTION_PLAN_FILE).read_bytes()).hexdigest()
    sk._seal_pin_digest(str(run_dir), digest.upper(), key=sk.DECEPTION_SEAL_KEY)
    assert sk.verify_deception_plan(str(run_dir)) == ""
