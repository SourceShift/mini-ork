"""SARIF 2.1.0 output for mini-ork's scanners, and the composite GitHub Action.

Each test maps to a kickoff Done When item: the builder's document shape and
fingerprint (1), ``--sarif`` on ``fallbacks`` with unchanged exit codes (2), on
``security_scan`` with redaction and unchanged stdout (3), and the Action's YAML
contract (4). Existing-scanner regressions (5), the combined pytest gate (6) and
``make lint`` (7) are run by the verifier, not asserted here.

The Action is mostly parsed, not executed: its structure, its env-only handling of
``args`` and the subcommands it names are checked. The one step that runs Python is
also executed, inside a hostile checkout.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

import mini_ork

REPO_ROOT = Path(mini_ork.__file__).resolve().parents[1]
ACTION = REPO_ROOT / "action.yml"

SAMPLE_RULES = {
    "silent-except": "handler swallows the exception",
    "returns-none": "handler returns None on error",
}
SAMPLE_RESULTS = [
    {"rule": "silent-except", "path": "pkg/mod.py", "line": 12,
     "message": "except: pass at pkg/mod.py:12", "level": "warning"},
    {"rule": "returns-none", "path": "pkg/deep/other.py", "line": 34,
     "message": "returns None at pkg/deep/other.py:34", "level": "note"},
]

#: Built by concatenation: written as one literal it is a credential shape that
#: trips this repository's own secret scan, even in a fixture.
AWS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"
AWS_KEY_HELD = "AKIA" + "1234567890ABCDEF"


def _build_sarif(tool_name="t", tool_version="0", rules=None, results=None):
    from mini_ork.verify.sarif import build_sarif

    return build_sarif(
        tool_name, tool_version,
        SAMPLE_RULES if rules is None else rules,
        SAMPLE_RESULTS if results is None else results,
    )


def _results(doc):
    return doc["runs"][0]["results"]


def _driver(doc):
    return doc["runs"][0]["tool"]["driver"]


# ── Done When 1 — build_sarif ────────────────────────────────────────────────


def test_build_sarif_structure_two_results():
    doc = _build_sarif("mini-ork-fallbacks", "9.9.9")

    assert doc["$schema"] == "https://json.schemastore.org/sarif-2.1.0.json"
    assert doc["version"] == "2.1.0"
    assert len(doc["runs"]) == 1

    driver = _driver(doc)
    assert driver["name"] == "mini-ork-fallbacks"
    assert driver["version"] == "9.9.9"
    assert driver["informationUri"] == "https://github.com/SourceShift/mini-ork"
    declared = {entry["id"]: entry["shortDescription"]["text"]
                for entry in driver["rules"]}
    assert declared == SAMPLE_RULES

    results = _results(doc)
    assert len(results) == 2
    for sample, result in zip(SAMPLE_RESULTS, results):
        assert result["ruleId"] == sample["rule"]
        assert result["level"] == sample["level"]
        assert result["message"]["text"] == sample["message"]
        assert result["ruleId"] in declared  # every ruleId is in driver.rules
        physical = result["locations"][0]["physicalLocation"]
        assert physical["artifactLocation"]["uri"] == sample["path"]
        assert physical["region"]["startLine"] == sample["line"]
        assert physical["region"]["startLine"] >= 1


def test_build_sarif_partial_fingerprints():
    doc = _build_sarif()
    for sample in SAMPLE_RESULTS:
        expected = hashlib.sha256(
            f"{sample['rule']}:{sample['path']}:{sample['line']}".encode("utf-8")
        ).hexdigest()
        match = [r for r in _results(doc) if r["ruleId"] == sample["rule"]]
        assert len(match) == 1
        assert match[0]["partialFingerprints"]["primaryLocationLineHash"] == expected


@pytest.mark.parametrize("level", ["error", "warning", "note"])
def test_build_sarif_passes_level_through(level):
    doc = _build_sarif(
        rules={"r1": "one rule"},
        results=[{"rule": "r1", "path": "a.py", "line": 2,
                  "message": "m", "level": level}],
    )
    assert _results(doc)[0]["level"] == level


def test_build_sarif_normalizes_uris():
    doc = _build_sarif(
        rules={"r1": "one rule"},
        results=[
            {"rule": "r1", "path": "./pkg/a.py", "line": 3,
             "message": "m", "level": "note"},
            {"rule": "r1", "path": "src\\win.py", "line": 4,
             "message": "m", "level": "note"},
        ],
    )
    uris = [r["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
            for r in _results(doc)]
    assert uris == ["pkg/a.py", "src/win.py"]
    for uri in uris:
        assert not uri.startswith("./")
        assert "\\" not in uri


def test_build_sarif_clamps_start_line_to_one():
    doc = _build_sarif(
        rules={"r1": "one rule"},
        results=[
            {"rule": "r1", "path": "a.py", "line": 0,
             "message": "m", "level": "note"},
            {"rule": "r1", "path": "b.py", "line": -7,
             "message": "m", "level": "note"},
        ],
    )
    starts = [r["locations"][0]["physicalLocation"]["region"]["startLine"]
              for r in _results(doc)]
    assert starts == [1, 1]


def test_write_sarif_is_utf8_roundtrip_and_leaves_no_temp(tmp_path):
    from mini_ork.verify.sarif import write_sarif

    doc = _build_sarif(
        rules={"r1": "one rule"},
        results=[{"rule": "r1", "path": "a.py", "line": 2,
                  "message": "snowman ☃ and ≥ sign", "level": "warning"}],
    )
    target = tmp_path / "out.sarif"

    write_sarif(target, doc)

    assert json.loads(target.read_bytes().decode("utf-8")) == doc
    assert sorted(p.name for p in tmp_path.iterdir()) == ["out.sarif"]


# ── Done When 2 — mini-ork fallbacks --sarif ─────────────────────────────────

SILENT_SRC = (
    "value = compute()\n"
    "try:\n"
    "    value = compute()\n"
    "except:\n"
    "    pass\n"
)


def _run_fallbacks(args, cwd: Path):
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(REPO_ROOT) + (os.pathsep + existing if existing else "")
    return subprocess.run(
        [sys.executable, "-m", "mini_ork.cli.fallbacks", *[str(a) for a in args]],
        capture_output=True, text=True, cwd=str(cwd), env=env, timeout=300,
    )


def _write_silent_fixture(directory: Path) -> str:
    name = "fixture_silent.py"
    (directory / name).write_text(SILENT_SRC, encoding="utf-8")
    return name


def _except_line() -> int:
    return SILENT_SRC.splitlines().index("except:") + 1


def test_fallbacks_sarif_one_warning_on_except_line(tmp_path):
    fixture = _write_silent_fixture(tmp_path)

    plain = _run_fallbacks([fixture], tmp_path)
    with_sarif = _run_fallbacks([fixture, "--sarif", "out.sarif"], tmp_path)

    assert plain.returncode == 1
    assert with_sarif.returncode == plain.returncode

    doc = json.loads((tmp_path / "out.sarif").read_text(encoding="utf-8"))
    assert _driver(doc)["name"] == "mini-ork-fallbacks"
    results = _results(doc)
    assert len(results) == 1
    only = results[0]
    assert only["level"] == "warning"
    assert only["ruleId"] in {entry["id"] for entry in _driver(doc)["rules"]}
    physical = only["locations"][0]["physicalLocation"]
    assert physical["region"]["startLine"] == _except_line()
    uri = physical["artifactLocation"]["uri"]
    assert uri == fixture  # relative to the process cwd, no leading "./"
    assert "\\" not in uri


def test_fallbacks_sarif_combines_with_json(tmp_path):
    fixture = _write_silent_fixture(tmp_path)

    plain = _run_fallbacks([fixture, "--json"], tmp_path)
    both = _run_fallbacks([fixture, "--json", "--sarif", "out.sarif"], tmp_path)

    assert both.returncode == plain.returncode
    assert json.loads(both.stdout) == json.loads(plain.stdout)
    assert len(json.loads(plain.stdout)["findings"]) == 1
    assert len(_results(json.loads((tmp_path / "out.sarif").read_text(
        encoding="utf-8")))) == 1


def test_fallbacks_sarif_combines_with_all(tmp_path):
    _write_silent_fixture(tmp_path)
    (tmp_path / "clean.py").write_text("x = 1\n", encoding="utf-8")

    plain = _run_fallbacks(["--all"], tmp_path)
    both = _run_fallbacks(["--all", "--sarif", "all.sarif"], tmp_path)

    assert plain.returncode == 1
    assert both.returncode == plain.returncode
    doc = json.loads((tmp_path / "all.sarif").read_text(encoding="utf-8"))
    assert doc["version"] == "2.1.0"
    assert len(_results(doc)) == 1


# ── Done When 3 — security_scan --sarif, redacted ────────────────────────────


def _make_git_repo(tmp_path: Path, filename: str, line: str) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)
    (repo / filename).write_text(line, encoding="utf-8")
    return repo


def test_security_scan_sarif_is_error_level_from_rules(tmp_path, capsys):
    from mini_ork.verify import security_scan

    repo = _make_git_repo(tmp_path, "creds.py", f'KEY = "{AWS_KEY}"\n')
    out = tmp_path / "sec.sarif"

    rc_plain = security_scan.main(["--root", str(repo)])
    stdout_plain = capsys.readouterr().out
    rc_sarif = security_scan.main(["--root", str(repo), "--sarif", str(out)])
    stdout_sarif = capsys.readouterr().out

    assert rc_plain == 1
    assert rc_sarif == rc_plain
    assert json.loads(stdout_sarif) == json.loads(stdout_plain)  # stdout unchanged

    doc = json.loads(out.read_text(encoding="utf-8"))
    only = _results(doc)[0]
    assert only["level"] == "error"
    assert only["ruleId"] == "aws-access-key"
    assert only["locations"][0]["physicalLocation"]["region"]["startLine"] == 1
    declared = {entry["id"] for entry in _driver(doc)["rules"]}
    assert only["ruleId"] in declared
    assert declared <= {rule[0] for rule in security_scan.RULES}


def test_security_scan_sarif_never_carries_matched_text(tmp_path, capsys):
    from mini_ork.verify import security_scan

    repo = _make_git_repo(tmp_path, "settings.py", f'token = "{AWS_KEY_HELD}"\n')
    out = tmp_path / "secret.sarif"

    assert security_scan.main(["--root", str(repo), "--sarif", str(out)]) == 1
    capsys.readouterr()

    blob = out.read_text(encoding="utf-8")
    only = _results(json.loads(blob))[0]
    assert "AWS access key id" in only["message"]["text"]  # the rule's rationale
    assert AWS_KEY_HELD not in blob  # the matched text stays <redacted>


# ── Done When 4 — action.yml ─────────────────────────────────────────────────


def _load_action() -> dict:
    return yaml.safe_load(ACTION.read_text(encoding="utf-8"))


def _run_scripts(doc: dict) -> list[str]:
    return [
        step["run"]
        for step in doc["runs"]["steps"]
        if isinstance(step.get("run"), str)
    ]


def test_action_is_composite_with_documented_inputs():
    doc = _load_action()
    assert doc["runs"]["using"] == "composite"
    inputs = doc["inputs"]
    assert inputs["command"]["required"] is True
    assert inputs["args"]["default"] == ""
    assert inputs["sarif-file"]["default"] == "mini-ork.sarif"
    assert inputs["python-version"]["default"] == "3.12"
    assert inputs["upload-sarif"]["default"] == "true"


def test_action_steps_run_upload_and_summarize():
    doc = _load_action()
    steps = doc["runs"]["steps"]
    uses = {step.get("uses") for step in steps}
    # The major version is Dependabot's to move; the test pins the actions, not it.
    assert any(str(u).startswith("actions/setup-python@v") for u in uses)
    assert any(str(u).startswith("github/codeql-action/upload-sarif@v") for u in uses)

    setup = next(s for s in steps if str(s.get("uses")).startswith("actions/setup-python@v"))
    with_ = setup.get("with") or {}
    assert "inputs.python-version" in str(with_.get("python-version", ""))

    scripts = _run_scripts(doc)
    assert any("pip install" in run and "github.action_path" in run for run in scripts)
    assert any("--sarif" in run for run in scripts)

    upload = next(s for s in steps
                  if str(s.get("uses")).startswith("github/codeql-action/upload-sarif@v"))
    assert "inputs.upload-sarif" in (upload.get("if") or "")

    summaries = [s for s in steps if "GITHUB_STEP_SUMMARY" in (s.get("run") or "")]
    assert summaries
    assert any("always()" in (s.get("if") or "").lower() for s in summaries)


def test_action_args_travel_by_env_never_into_a_script():
    doc = _load_action()
    scripts = _run_scripts(doc)
    assert scripts

    for run in scripts:
        assert "${{ inputs.args }}" not in run

    carriers = [s for s in doc["runs"]["steps"]
                if "MO_ARGS" in (s.get("env") or {})]
    assert carriers
    assert any("${{ inputs.args }}" in str(s["env"].get("MO_ARGS"))
               for s in carriers)

    joined = "\n".join(scripts)
    assert "shlex.split" in joined
    assert "MO_ARGS" in joined
    assert not re.search(r"\beval\b", joined)
    assert "shell=True" not in joined


def test_action_names_only_registered_subcommands():
    from mini_ork.cli.main import SUBCOMMAND_REGISTRY

    doc = _load_action()
    raw = ACTION.read_text(encoding="utf-8")
    joined = "\n".join(_run_scripts(doc))

    tokens = set(re.findall(r"mini-ork\s+([A-Za-z][A-Za-z0-9-]*)", joined))
    assert not tokens - set(SUBCOMMAND_REGISTRY), (
        "action.yml invokes unregistered subcommand(s): %s"
        % sorted(tokens - set(SUBCOMMAND_REGISTRY))
    )
    assert "mini_ork.verify.security_scan" in raw  # module form for security-scan
    for name in ("fallbacks", "certify", "eval-report"):
        assert re.search(r"\b%s\b" % re.escape(name), raw), name


def _run_action_step(tmp_path, checkout, command):
    """The action's own run script, started in ``checkout`` as GitHub does."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python").write_text('#!/bin/sh\nexec "%s" "$@"\n' % sys.executable)
    (bin_dir / "python").chmod(0o755)
    step = next(s for s in _load_action()["runs"]["steps"] if s.get("id") == "run")
    return subprocess.run(
        ["bash", "-c", step["run"]], cwd=checkout, capture_output=True, text=True,
        env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
             # Stands in for `pip install`: the real package, off the checkout.
             "PYTHONPATH": str(REPO_ROOT), "MINI_ORK_ROOT": str(REPO_ROOT),
             "MINI_ORK_HOME": str(tmp_path / "home"), "MO_COMMAND": command,
             "MO_ARGS": "", "MO_SARIF_FILE": "out.sarif"})


@pytest.mark.parametrize("command", ["fallbacks", "security-scan"])
def test_action_never_executes_code_from_the_checkout_it_scans(tmp_path, command):
    """On a pull request the working directory is the author's code, and both
    ``python -`` and ``python -m`` put the working directory first on the import
    path: a checked-in ``json.py`` would run with the workflow's token."""
    checkout, fired = tmp_path / "checkout", tmp_path / "fired"
    checkout.mkdir()
    trap = "open(%r, 'a').write(__name__ + chr(10))\n" % str(fired)
    for name in ("shlex.py", "subprocess.py", "json.py", "sqlite3.py", "yaml.py"):
        (checkout / name).write_text(trap)
    (checkout / "mini_ork").mkdir()
    (checkout / "mini_ork" / "__init__.py").write_text(trap)
    for args in (["init", "-q"], ["add", "."],
                 ["-c", "user.name=t", "-c", "user.email=t@t", "-c",
                  "commit.gpgsign=false", "commit", "-qm", "pr"]):
        subprocess.run(["git", *args], cwd=checkout, check=True, capture_output=True)
    done = _run_action_step(tmp_path, checkout, command)
    assert not fired.exists(), fired.read_text()
    assert (checkout / "out.sarif").is_file(), done.stderr[-800:]


def test_action_never_uploads_a_report_it_did_not_write(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "out.sarif").write_text('{"planted": true}')
    done = _run_action_step(tmp_path, checkout, "no-such-command")
    assert done.returncode != 0
    assert not (checkout / "out.sarif").exists()
