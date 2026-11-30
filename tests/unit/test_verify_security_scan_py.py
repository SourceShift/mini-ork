"""Tests for SEC-G06-T05: the deterministic ``code-fix`` security gate.

Covers ``mini_ork.verify.security_scan``'s rule table, allowance marker, added-
line scan and ``build_added``, plus the ``recipes/code-fix/verifiers/security.py``
envelope end to end. Hermetic: every git repo lives under ``tmp_path``.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import mini_ork
from mini_ork.verify import security_scan as ss

REPO_ROOT = Path(mini_ork.__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "recipes" / "code-fix" / "verifiers" / "security.py"

# Assembled at runtime: the canonical AWS documentation example key is itself a
# credential shape, so written as a literal it trips this repository's own
# pre-push secret lens — including in a fixture that never leaves the sandbox.
AWS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"

requires_git = pytest.mark.skipif(
    shutil.which("git") is None, reason="git is not installed"
)


def _added(**paths):
    """``_added(**{"a.py": "x\\ny"})`` -> ``{"a.py": {1: "x", 2: "y"}}``."""
    return {
        path: {i: line for i, line in enumerate(text.split("\n"), start=1)}
        for path, text in paths.items()
    }


def _rules(added):
    return [finding.rule for finding in ss.scan_added(added)]


def _rules_with_base(added, base_lines):
    return [finding.rule for finding in ss.scan_added(added, base_lines)]


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=60,
    )


def _make_repo(tmp_path, name="repo"):
    repo = tmp_path / name
    repo.mkdir()
    assert _git(repo, "init", "-q").returncode == 0
    assert _git(repo, "config", "user.email", "test@example.invalid").returncode == 0
    assert _git(repo, "config", "user.name", "Security Test").returncode == 0
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    assert _git(repo, "add", ".").returncode == 0
    assert _git(repo, "commit", "-q", "-m", "base").returncode == 0
    return repo


def _commit_all(repo, message):
    assert _git(repo, "add", ".").returncode == 0
    assert _git(repo, "commit", "-q", "-m", message).returncode == 0


# ---------------------------------------------------------------------------
# rules
# ---------------------------------------------------------------------------

def test_rules_table_carries_every_rule_id():
    ids = [entry[0] for entry in ss.RULES]
    assert {
        "private-key", "aws-access-key", "github-token", "provider-api-key",
        "slack-token", "credential-literal", "world-writable", "tls-verify-off",
        "shell-exec", "eval-exec", "os-popen", "yaml-unsafe",
        "unsafe-deserialization",
    } <= set(ids)
    # Every entry is (rule, pattern, why, path_suffixes); a repeated id carries
    # a differently scoped matcher (the data-file credential forms).
    assert all(len(entry) == 4 for entry in ss.RULES)


def test_finding_is_frozen_and_redacted():
    finding = ss.Finding("a.py", 1, "aws-access-key", "AWS access key id")
    assert finding.text == "<redacted>"
    from dataclasses import FrozenInstanceError

    with pytest.raises(FrozenInstanceError):
        finding.text = "leak"


def test_credential_literal_boundaries():
    assert _rules(_added(**{"a.py": 'password = "hunter2hunter2"'})) == ["credential-literal"]
    assert _rules(_added(**{"a.py": "api_key: 'abcdef123456'"})) == ["credential-literal"]
    assert _rules(_added(**{"a.py": 'password = os.environ["PW"]'})) == []
    assert _rules(_added(**{"a.py": 'password = ""'})) == []


def test_aws_access_key_boundaries():
    assert _rules(_added(**{"a.py": f'key = "{AWS_KEY}"'})) == ["aws-access-key"]
    assert _rules(_added(**{"a.py": "AKIA1234"})) == []


# Assembled at runtime: this repository's merge guard scans the diff for
# credential shapes, and a fixture is not a reason to write one into source.
_FAKE_PRIVATE_KEY = "-----BEGIN RSA PRIVATE " + "KEY-----"
_FAKE_GITHUB_TOKEN = "gh" + "p_" + "16C7e42F292c6912E7710c838347Ae178B4a"
_FAKE_SLACK_TOKEN = "xox" + "b-123456789012-abcdefGHIJ"
_FAKE_PROVIDER_KEY = "sk" + "-proj-abc123def456ghi789jkl012"


@pytest.mark.parametrize("line,rule", [
    (_FAKE_PRIVATE_KEY, "private-key"),
    (f'token = "{_FAKE_GITHUB_TOKEN}"', "github-token"),
    (f'token = "{_FAKE_SLACK_TOKEN}"', "slack-token"),
    (f'key = "{_FAKE_PROVIDER_KEY}"', "provider-api-key"),
])
def test_token_rules_fire(line, rule):
    assert _rules(_added(**{"a.py": line})) == [rule]


@pytest.mark.parametrize("line", [
    "-----BEGIN CERTIFICATE-----",
    'token = "ghp_short"',
    'token = "xox"',
    'key = "sk-short"',
])
def test_token_rules_stay_quiet(line):
    assert _rules(_added(**{"a.py": line})) == []


@pytest.mark.parametrize("line,rule", [
    ("chmod 777 /tmp/x", "world-writable"),
    ("chmod -R 0777 /var/lib", "world-writable"),
    ("requests.get(url, verify=False)", "tls-verify-off"),
    ("result = os.system(cmd)", "shell-exec"),
    ("subprocess.run(cmd, shell=True)", "shell-exec"),
    ("subprocess.run(cmd, shell=use_shell)", "shell-exec"),
    ("pickle.loads(blob)", "unsafe-deserialization"),
    ("yaml.load(stream)", "yaml-unsafe"),
    ("eval(payload)", "eval-exec"),
    ("exec(code)", "eval-exec"),
    ("os.popen(cmd)", "os-popen"),
    ("os.chmod(path, 0o777)", "world-writable"),
])
def test_dangerous_rules_fire(line, rule):
    assert _rules(_added(**{"a.py": line})) == [rule]


@pytest.mark.parametrize("path,line", [
    ("config.env", "PASSWORD=hunter2hunter2"),
    ("config.json", '"password": "hunter2hunter2"'),
    ("config.yaml", "api_key: hunter2hunter2"),
])
def test_credential_literal_fires_in_data_files(path, line):
    assert "credential-literal" in _rules(_added(**{path: line}))


@pytest.mark.parametrize("path,line", [
    ("app.py", "obj.eval()"),
    ("app.py", "yaml.load(f, Loader=yaml.SafeLoader)"),
    ("app.py", "yaml.load(f, Loader=yaml.CSafeLoader)"),
    ("app.py", "subprocess.run(cmd, shell=False)"),
    ("app.py", "subprocess.run(cmd, shell=None)"),
    ("app.py", "shell = Path(env.get(\"SHELL\", \"\")).name"),
    ("app.py", "os.chmod(p, 0o644)"),
    ("notes.md", "PASSWORD=hunter2hunter2"),
])
def test_new_rules_stay_silent_on_their_negative_twins(path, line):
    assert _rules(_added(**{path: line})) == []


@pytest.mark.parametrize("path,line", [
    # Env-var *references* in this repo's own secure-tier config shape: the key
    # names where the secret lives, it does not carry one.
    ("config.yaml", "api_key_env: GLM_API_KEY"),
    ("config.yaml", "token_env: OPENBAO_TOKEN"),
    ("config.yaml", "inject_secret: ANTHROPIC_API_KEY"),
    ("config.yaml", "secret_name: MO_RSI_IMPACT_SECRET"),
    ("config.yaml", "token_key: CN_TOKEN"),
    ("config.yaml", "OPENBAO_TOKEN: ${OPENBAO_TOKEN:?set OPENBAO_TOKEN}"),
])
def test_data_file_credential_form_ignores_env_var_references(path, line):
    assert _rules(_added(**{path: line})) == []


@pytest.mark.parametrize("path", [
    ".env", ".env.local", ".env.production", "prod.env",
])
def test_dotenv_form_covers_env_variants(path):
    assert _rules(_added(**{path: "PASSWORD=hunter2hunter2"})) == [
        "credential-literal"
    ]


@pytest.mark.parametrize("line", [
    "os.chmod(p, mode=0o777)",
    "os.chmod(p, 0O777)",
    "Path(p).chmod(0o7777)",
])
def test_world_writable_covers_keyword_and_upper_literals(line):
    assert _rules(_added(**{"a.py": line})) == ["world-writable"]


def test_yaml_unsafe_comment_mention_does_not_excuse():
    """A comment naming SafeLoader is not the ``Loader=`` keyword."""
    assert _rules(_added(**{"a.py": "yaml.load(f)  # TODO SafeLoader"})) == [
        "yaml-unsafe"
    ]


@pytest.mark.parametrize("line", [
    "chmod 755 /tmp/x",
    "requests.get(url, verify=True)",
    "os.path.exists(cmd)",
    "subprocess.run(cmd, shell=False)",
    "pickle.dumps(obj)",
    "yaml.safe_load(stream)",
])
def test_dangerous_rules_stay_quiet(line):
    assert _rules(_added(**{"a.py": line})) == []


def test_no_text_leak():
    findings = ss.scan_added(_added(**{"leak.py": f'aws = "{AWS_KEY}"'}))
    assert [f.rule for f in findings] == ["aws-access-key"]
    assert all(f.text == "<redacted>" for f in findings)
    assert AWS_KEY not in repr(findings)
    assert AWS_KEY not in str(findings)


def test_allowance_marker_excuses_only_named_rule():
    excused_line = f'x = "{AWS_KEY}"  # sec-allow: aws-access-key'
    excused = _rules_with_base(
        _added(**{"a.py": excused_line}), {"a.py": {excused_line}}
    )
    assert excused == []
    wrong_line = f'x = "{AWS_KEY}"  # sec-allow: github-token'
    wrong = _rules_with_base(
        _added(**{"a.py": wrong_line}), {"a.py": {wrong_line}}
    )
    assert wrong == ["aws-access-key"]


def test_marker_present_at_base_still_excuses():
    line = "os.system(cmd)  # sec-allow: shell-exec"
    assert ss.scan_added(
        {"app.py": {1: line}}, base_lines={"app.py": {line}}
    ) == []


def test_scan_added_without_base_lines_fails_closed():
    line = "os.system(cmd)  # sec-allow: shell-exec"
    without_base = {f.rule for f in ss.scan_added({"app.py": {1: line}})}
    empty_base = {
        f.rule for f in ss.scan_added(
            {"app.py": {1: line}}, base_lines={}
        )
    }
    assert without_base == {"shell-exec", "self-waiver"}
    assert empty_base == {"shell-exec", "self-waiver"}


def test_added_marker_yields_the_finding_and_one_self_waiver():
    findings = ss.scan_added(
        {"app.py": {7: "os.system(cmd)  # sec-allow: shell-exec"}}
    )
    rules = [finding.rule for finding in findings]
    assert "shell-exec" in rules
    waivers = [finding for finding in findings if finding.rule == "self-waiver"]
    assert len(waivers) == 1
    assert waivers[0].path == "app.py"
    assert waivers[0].line == 7
    assert "sec-allow marker added by the change under review" in waivers[0].why
    assert all(finding.text == "<redacted>" for finding in findings)
    assert "os.system" not in repr(findings)


def test_allowance_case_sensitive_and_multi():
    assert ss.allowance("x = 1  # sec-allow: aws-access-key") == frozenset({"aws-access-key"})
    assert ss.allowance("y  # sec-allow: aws-access-key,world-writable") == frozenset(
        {"aws-access-key", "world-writable"}
    )
    assert ss.allowance("x = 1") == frozenset()
    assert ss.allowance("# SEC-ALLOW: aws-access-key") == frozenset()


def test_comments_and_test_paths_are_still_scanned():
    findings = ss.scan_added({
        "note.py": {1: '# password = "hunter2hunter2"'},
        "noqa.py": {1: f'key = "{AWS_KEY}"  # noqa'},
        "tests/unit/test_fixture.py": {1: 'secret = "supersecret42"'},
    })
    assert [(f.path, f.line, f.rule) for f in findings] == [
        ("noqa.py", 1, "aws-access-key"),
        ("note.py", 1, "credential-literal"),
        ("tests/unit/test_fixture.py", 1, "credential-literal"),
    ]


def test_scan_added_sorted_by_path_line_rule():
    added = {
        "b.py": {2: '    password = "hunter2hunter2"', 3: "", 4: "   "},
        "a.py": {7: f'password = "{AWS_KEY}"', 9: "chmod 777 /tmp"},
    }
    findings = ss.scan_added(added)
    assert [(f.path, f.line, f.rule) for f in findings] == [
        ("a.py", 7, "aws-access-key"),
        ("a.py", 7, "credential-literal"),
        ("a.py", 9, "world-writable"),
        ("b.py", 2, "credential-literal"),
    ]


# ---------------------------------------------------------------------------
# build_added
# ---------------------------------------------------------------------------

@requires_git
def test_build_added_reads_untracked_files(tmp_path):
    repo = _make_repo(tmp_path)
    (repo / "leaky.py").write_text(f'key = "{AWS_KEY}"\nx = 1\n', encoding="utf-8")
    (repo / "pkg").mkdir()
    (repo / "pkg" / "note.py").write_text("ok = 1\n", encoding="utf-8")

    added, unreadable = ss.build_added(str(repo), "")

    assert unreadable == []
    assert set(added) == {"leaky.py", "pkg/note.py"}
    assert added["leaky.py"] == {1: f'key = "{AWS_KEY}"', 2: "x = 1"}
    findings = ss.scan_added(added)
    assert [(f.path, f.line, f.rule) for f in findings] == [("leaky.py", 1, "aws-access-key")]


@requires_git
def test_build_added_bogus_base_returns_empty_pair(tmp_path):
    repo = _make_repo(tmp_path)
    (repo / "leaky.py").write_text(f'key = "{AWS_KEY}"\n', encoding="utf-8")
    assert ss.build_added(str(repo), "deadbeef") == ({}, [])

    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "leaky.py").write_text(f'key = "{AWS_KEY}"\n', encoding="utf-8")
    assert ss.build_added(str(plain), "") == ({}, [])


@requires_git
def test_build_added_reads_untracked_paths_git_would_quote(tmp_path):
    """A space or a non-ASCII byte must not be enough to hide a credential.

    Git's default porcelain C-escapes such paths (``"odd name \\303\\274.py"``).
    De-quoting that without unescaping points at a file that does not exist, so
    the file is reported unreadable and never scanned — the gate would pass a
    diff that plainly contains a key. ``status -z`` sidesteps quoting entirely.
    """
    repo = _make_repo(tmp_path)
    odd = repo / "odd name ü.py"
    odd.write_text(f'key = "{AWS_KEY}"\n', encoding="utf-8")

    added, unreadable = ss.build_added(str(repo), "")

    assert unreadable == []
    assert list(added) == ["odd name ü.py"]
    assert [f.rule for f in ss.scan_added(added)] == ["aws-access-key"]


@requires_git
def test_collect_added_skips_untracked_files_outside_the_surface(tmp_path):
    """Off-surface untracked files are skipped by path, never read then dropped."""
    repo = _make_repo(tmp_path)
    (repo / "leaky.py").write_text(f'key = "{AWS_KEY}"\n', encoding="utf-8")
    (repo / "other.py").write_text(f'key = "{AWS_KEY}"\n', encoding="utf-8")

    added, unreadable, measured = ss.collect_added(
        str(repo), "", only={"leaky.py"}
    )

    assert measured is True
    assert list(added) == ["leaky.py"]
    assert unreadable == []


@requires_git
def test_collect_added_ignores_repo_diff_drivers(tmp_path):
    """A repo-controlled diff driver must not be able to blank out its own diff.

    Without ``--no-ext-diff`` this returns nothing and the gate passes a diff
    that plainly contains a credential.
    """
    repo = _make_repo(tmp_path)
    (repo / "leaky.py").write_text("x = 1\n", encoding="utf-8")
    _commit_all(repo, "clean fixture")
    (repo / "leaky.py").write_text(f'key = "{AWS_KEY}"\n', encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "config", "diff.external", "true"], check=False,
    )
    added, _unreadable = ss.build_added(str(repo), "HEAD")
    assert any(
        AWS_KEY in line for lines in added.values() for line in lines.values()
    )


@requires_git
def test_collect_added_with_base_exposes_base_lines_and_unscanned(tmp_path):
    """The opt-in form carries base lines without changing the legacy arity."""
    repo = _make_repo(tmp_path)
    marker = "os.system(cmd)  # sec-allow: shell-exec"
    (repo / "app.py").write_text("x = 1\n" + marker + "\n", encoding="utf-8")
    _commit_all(repo, "marker at base")
    (repo / "app.py").write_text(
        "x = 1\n" + marker + "\n" + marker + "\n", encoding="utf-8"
    )

    added, unreadable, measured, base_lines, unscanned = ss.collect_added(
        str(repo), "HEAD", with_base=True
    )
    assert measured is True
    assert unreadable == []
    assert unscanned == []
    assert base_lines["app.py"] == {"x = 1", marker}
    # The second copy of the marker existed at base, so it is a real allowance.
    assert ss.scan_added(added, base_lines) == []


@requires_git
def test_sarif_declares_self_waiver_only_when_a_finding_uses_it(tmp_path, capsys):
    """The driver rule table stays within ``RULES`` unless self-waiver fires."""
    repo = _make_repo(tmp_path)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    _commit_all(repo, "base")
    (repo / "app.py").write_text(
        "x = 1\nos.system(cmd)  # sec-allow: shell-exec\n", encoding="utf-8"
    )
    out = tmp_path / "self-waiver.sarif"

    assert ss.main(["--root", str(repo), "--sarif", str(out)]) == 1
    capsys.readouterr()

    doc = json.loads(out.read_text(encoding="utf-8"))
    declared = {rule["id"] for rule in doc["runs"][0]["tool"]["driver"]["rules"]}
    assert "self-waiver" in declared
    assert {r["ruleId"] for r in doc["runs"][0]["results"]} <= declared

    # A clean diff declares no rule it cannot emit.
    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "fine.py").write_text("y = 1\n", encoding="utf-8")
    clean = tmp_path / "clean.sarif"
    assert ss.main(["--root", str(repo), "--sarif", str(clean)]) == 0
    capsys.readouterr()
    doc = json.loads(clean.read_text(encoding="utf-8"))
    declared = {rule["id"] for rule in doc["runs"][0]["tool"]["driver"]["rules"]}
    assert declared <= {rule[0] for rule in ss.RULES}


@requires_git
def test_a_binary_path_is_reported_unscanned_and_not_scanned(tmp_path):
    """A path git renders as NUL-bearing text is unscanned, never clean."""
    repo = _make_repo(tmp_path)
    (repo / ".gitattributes").write_text("*.bin binary\n", encoding="utf-8")
    _commit_all(repo, "attributes")
    (repo / "blob.bin").write_bytes(b"PK\x03\x04\x00\x00\x00\x00BINARYDATA")
    assert _git(repo, "add", "blob.bin").returncode == 0

    added, unreadable, measured, _base_lines, unscanned = ss.collect_added(
        str(repo), "HEAD", with_base=True
    )
    assert measured is True
    assert unreadable == []
    assert unscanned == [{"path": "blob.bin", "reason": "binary"}]
    assert "blob.bin" not in added


# ---------------------------------------------------------------------------
# recipes/code-fix/verifiers/security.py end to end
# ---------------------------------------------------------------------------

def _run_verifier(repo, touched, pythonpath=None, extra_env=None):
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("MO_", "MINI_ORK_"))
    }
    env["MO_TARGET_CWD"] = str(repo)
    env["MINI_ORK_TOUCHED_FILES"] = touched
    if pythonpath is None:
        pythonpath = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = pythonpath
    env.update(extra_env or {})
    return subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=str(repo), env=env,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=180,
    )


@requires_git
def test_verifier_fails_on_seeded_credential(tmp_path):
    repo = _make_repo(tmp_path)
    (repo / "leaky.py").write_text(
        f'key = "{AWS_KEY}"\nchmod 777 /tmp/x\n', encoding="utf-8"
    )
    proc = _run_verifier(repo, touched="leaky.py")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    envelope = json.loads(proc.stdout.strip())
    assert envelope["verifier"] == "security"
    assert envelope["verdict"] == "fail"
    assert envelope["pass"] is False
    assert envelope["failed_checks"] == ["aws-access-key", "world-writable"]
    assert envelope["checks_run"] == [
        "no-credential-in-diff", "no-dangerous-api-in-diff"
    ]
    assert envelope["evidence_path"] is None
    assert [c["name"] for c in envelope["checks"]] == [
        "no-credential-in-diff", "no-dangerous-api-in-diff"
    ]
    assert all(f["text"] == "<redacted>" for f in envelope["findings"])
    assert AWS_KEY not in proc.stdout


@requires_git
def test_verifier_fails_on_a_self_granted_marker(tmp_path):
    """A marker added by the change under review excuses nothing."""
    repo = _make_repo(tmp_path)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    _commit_all(repo, "base")
    (repo / "app.py").write_text(
        "x = 1\nos.system(cmd)  # sec-allow: shell-exec\n", encoding="utf-8"
    )

    proc = _run_verifier(repo, touched="app.py")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    envelope = json.loads(proc.stdout.strip())
    rules = {finding["rule"] for finding in envelope["findings"]}
    assert "shell-exec" in rules
    assert "self-waiver" in rules
    assert envelope["pass"] is False


@requires_git
def test_verifier_abstains_on_a_binary_path(tmp_path):
    """A path the scan could not read is an abstention, never a pass."""
    repo = _make_repo(tmp_path)
    (repo / ".gitattributes").write_text("*.bin binary\n", encoding="utf-8")
    _commit_all(repo, "attributes")
    (repo / "blob.bin").write_bytes(b"PK\x03\x04\x00\x00\x00\x00BINARYDATA")
    assert _git(repo, "add", "blob.bin").returncode == 0

    proc = _run_verifier(repo, touched="blob.bin")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    envelope = json.loads(proc.stdout.strip())
    assert envelope["verdict"] == "abstain", envelope
    assert envelope["pass"] is False
    assert "binary" in envelope["error_summary"]


@requires_git
def test_verifier_passes_clean_touched_file(tmp_path):
    repo = _make_repo(tmp_path)
    (repo / "leaky.py").write_text("x = 1\n", encoding="utf-8")
    _commit_all(repo, "clean fixture")
    proc = _run_verifier(repo, touched="leaky.py")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    envelope = json.loads(proc.stdout.strip())
    assert envelope["verdict"] == "pass"
    assert envelope["pass"] is True
    assert envelope["findings"] == []
    assert envelope["failed_checks"] == []
    assert envelope["reasons"] == []
    details = " ".join(c.get("detail", "") for c in envelope["checks"])
    assert "no added lines" in details or "0 added lines across 0 files" in details


@requires_git
def test_verifier_loads_the_scanner_by_path_when_the_package_is_not_importable(tmp_path):
    """The file-load fallback must find the engine, not ``recipes/``.

    With no repo on ``PYTHONPATH`` the package import cannot succeed, so the
    whole check rides on the path fallback. A ``parents[2]`` taken from the file
    instead of its directory lands in ``recipes/``, the module is "not found",
    and the gate abstains on a diff that plainly holds a credential — a silent
    downgrade from fail to abstain that no other test would notice.
    """
    repo = _make_repo(tmp_path)
    (repo / "leaky.py").write_text(f'key = "{AWS_KEY}"\n', encoding="utf-8")
    proc = _run_verifier(repo, touched="leaky.py", pythonpath="")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    envelope = json.loads(proc.stdout.strip())
    assert envelope["verdict"] == "fail", envelope
    assert "security scanner module not found" not in proc.stderr


@requires_git
def test_verifier_ignores_dirty_files_outside_the_surface(tmp_path):
    """A credential in a file the run never touched is not this run's refutation."""
    repo = _make_repo(tmp_path)
    (repo / "leaky.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "unrelated.py").write_text(f'key = "{AWS_KEY}"\n', encoding="utf-8")
    proc = _run_verifier(repo, touched="leaky.py")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    envelope = json.loads(proc.stdout.strip())
    assert envelope["verdict"] == "pass"
    assert envelope["findings"] == []


@requires_git
def test_verifier_empty_surface_never_fakes_a_refutation(tmp_path):
    repo = _make_repo(tmp_path)
    proc = _run_verifier(repo, touched="")
    envelope = json.loads(proc.stdout.strip())
    assert proc.returncode in (0, 1)
    if proc.returncode == 1:
        assert envelope["findings"], "exit 1 with empty findings fakes a refutation"
    if envelope.get("verdict") == "abstain":
        assert envelope["pass"] is False
        assert envelope["status"] == "unverified"
        assert envelope["failure_kind"] == "toolchain"


@requires_git
def test_verifier_abstains_when_git_cannot_measure(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "leaky.py").write_text(f'key = "{AWS_KEY}"\n', encoding="utf-8")
    proc = _run_verifier(plain, touched="leaky.py")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    envelope = json.loads(proc.stdout.strip())
    assert envelope["verdict"] == "abstain"
    assert envelope["pass"] is False
    assert envelope["status"] == "unverified"
    assert envelope["failure_kind"] == "toolchain"
    assert envelope["reasons"]


@requires_git
def test_verifier_abstains_when_the_operator_turns_it_off(tmp_path):
    """An off switch abstains — it must never be a way to make the gate pass."""
    repo = _make_repo(tmp_path)
    (repo / "leaky.py").write_text(f'key = "{AWS_KEY}"\n', encoding="utf-8")
    proc = _run_verifier(repo, touched="leaky.py", extra_env={
        "MO_SECURITY_SCANNER": "off",
    })
    assert proc.returncode == 0, proc.stdout + proc.stderr
    envelope = json.loads(proc.stdout.strip())
    assert envelope["verdict"] == "abstain"
    assert envelope["pass"] is False
    assert envelope["status"] == "unverified"
    assert envelope["failure_kind"] == "toolchain"
    assert envelope["reasons"]


@requires_git
def test_verifier_scans_a_tracked_file_git_would_quote(tmp_path):
    """A non-ASCII filename must not be dropped between the surface and the diff.

    Git quotes the ``+++`` header for such a path. If the parser keeps the
    quotes, the added lines land under a key the touched-file surface never
    names, the intersection is empty, and the gate passes a file it never read.
    """
    repo = _make_repo(tmp_path)
    odd = repo / "odd name ü.py"
    odd.write_text("x = 1\n", encoding="utf-8")
    _commit_all(repo, "clean fixture")
    odd.write_text(f'key = "{AWS_KEY}"\n', encoding="utf-8")

    proc = _run_verifier(repo, touched="odd name ü.py")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    envelope = json.loads(proc.stdout.strip())
    assert envelope["failed_checks"] == ["aws-access-key"]
    assert envelope["findings"][0]["path"] == "odd name ü.py"


@requires_git
def test_verifier_sees_a_staged_change(tmp_path):
    """The publisher stages before committing; `git diff` alone cannot see it."""
    repo = _make_repo(tmp_path)
    (repo / "leaky.py").write_text("x = 1\n", encoding="utf-8")
    _commit_all(repo, "clean fixture")
    (repo / "leaky.py").write_text(f'key = "{AWS_KEY}"\n', encoding="utf-8")
    _commit_all_staged_only = _git(repo, "add", "leaky.py")
    assert _commit_all_staged_only.returncode == 0

    proc = _run_verifier(repo, touched="leaky.py")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    envelope = json.loads(proc.stdout.strip())
    assert envelope["failed_checks"] == ["aws-access-key"]


@requires_git
def test_verifier_abstains_when_a_changed_path_cannot_be_read(tmp_path):
    """An unreadable path in the run's own surface was never scanned.

    Reporting a pass would claim a coverage the gate does not have — and a
    dangling symlink is a cheap way to produce one.
    """
    repo = _make_repo(tmp_path)
    (repo / "ghost.py").symlink_to(repo / "nowhere.py")

    proc = _run_verifier(repo, touched="ghost.py")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    envelope = json.loads(proc.stdout.strip())
    assert envelope["verdict"] == "abstain", envelope
    assert envelope["failure_kind"] == "toolchain"
    assert "could not be read" in envelope["error_summary"]


@requires_git
def test_collect_added_translates_paths_under_a_subdirectory_root(tmp_path):
    """A gate rooted below the repo root must still read the changed file.

    ``git -C <sub>`` reports repo-root paths, so without stripping the prefix
    the untracked harvest stats ``pkg/sub/a.py`` under ``pkg/sub`` and calls the
    file unreadable — no line is ever scanned.
    """
    repo = _make_repo(tmp_path)
    sub = repo / "pkg" / "sub"
    sub.mkdir(parents=True)
    (sub / "leaky.py").write_text(f'key = "{AWS_KEY}"\n', encoding="utf-8")

    added, unreadable, measured = ss.collect_added(str(sub), "")

    assert measured is True
    assert unreadable == []
    assert "leaky.py" in added
    assert [f.rule for f in ss.scan_added(added)] == ["aws-access-key"]


@requires_git
def test_verifier_discards_an_unresolvable_scoped_base(tmp_path):
    """A base nobody can resolve must not blind the gate.

    Diffing against a bogus ref fails, ``measured`` goes False, and the gate
    abstains — so a seeded credential would go unreported. The ref is therefore
    dropped in favour of ``HEAD``, and the credential is found.
    """
    repo = _make_repo(tmp_path)  # already committed
    (repo / "base.txt").write_text(f'key = "{AWS_KEY}"\n', encoding="utf-8")

    proc = _run_verifier(
        repo, touched="base.txt",
        extra_env={"MO_GOAL_SCOPED_BASE": "deadbeefdeadbeef"},
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    envelope = json.loads(proc.stdout.strip())
    assert envelope["failed_checks"] == ["aws-access-key"], envelope


# ── review fixes: multi-line shell kwarg, credential key gaps ───────────────


def test_shell_kwarg_on_its_own_line_of_a_multiline_call():
    """A multi-line call puts ``shell=<var>`` at the start of its own line."""
    added = _added(**{"run.py": "subprocess.run(\n    cmd,\n    shell=use_shell,\n)"})
    assert "shell-exec" in _rules(added)


def test_shell_assignment_with_spaces_is_still_clean():
    assert "shell-exec" not in _rules(_added(**{"run.py": "shell = Path(cmd)"}))


def test_quoted_env_reference_in_json_is_not_a_literal():
    added = _added(**{"cfg.json": '  "password": "${DB_PASSWORD}",'})
    assert "credential-literal" not in _rules(added)


def test_uppercase_yaml_key_is_a_credential():
    assert "credential-literal" in _rules(_added(**{"cfg.yaml": "PASSWORD: hunter2hunter2"}))


def test_single_line_json_object_member_is_a_credential():
    added = _added(**{"cfg.json": '{"user": "a", "password": "hunter2hunter2"}'})
    assert "credential-literal" in _rules(added)


def test_api_key_env_naming_a_variable_stays_clean():
    added = _added(**{"providers.yaml": "    api_key_env: GLM_API_KEY"})
    assert "credential-literal" not in _rules(added)


def test_eval_exec_definitions_are_not_calls():
    """``def eval(...)`` defines a method; only a bare call is eval of data."""
    assert "eval-exec" not in _rules(_added(**{"m.py": "    def eval(self, ctx):"}))
    assert "eval-exec" not in _rules(_added(**{"m.py": "    async def exec(self):"}))
    assert "eval-exec" not in _rules(_added(**{"m.py": "model.eval()"}))
    assert "eval-exec" in _rules(_added(**{"m.py": "value = eval(expr)"}))
