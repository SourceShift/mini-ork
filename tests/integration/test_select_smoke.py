"""Integration smoke test for ``python -m mini_ork.verify.select`` (VF-K17a).

Builds three candidate run directories in the formats real runs produce, then
drives the CLI as a subprocess exactly as the pipeline would:

* candidate A: every required level PROVEN, independent check pass, small diff;
* candidate B: same levels and check, larger diff and a higher model score;
* candidate C: ``preserve`` REFUTED, so it must be dropped, never ranked.

A one-test matrix separates A from B, so execution evidence and a
discrimination vote both outrank B's higher model score. The smoke then
degrades A to UNVERIFIED (B must win, still publish) and finally refutes every
candidate (exit 1, decision ``none``).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

PASSING_SLOT = {
    "verdict": None,
    "reason": "check fails on base and passes on the patch",
}


def _run_cli(*args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{ROOT}{os.pathsep}{existing}" if existing else str(ROOT)
    return subprocess.run(
        [sys.executable, "-m", "mini_ork.verify.select", *args],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
    )


def _read_result(path: Path) -> dict:
    """Read the result document, whether compact, pretty-printed or behind logs."""

    text = path.read_text(encoding="utf-8")
    try:
        whole = json.loads(text)
    except ValueError:
        whole = None
    if isinstance(whole, dict):
        return whole
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    raise AssertionError(f"no JSON object in {path}: {text!r}")


def _write_candidate(
    root: Path,
    name: str,
    *,
    levels: dict[str, str],
    levels_required: list[str],
    model_score: float,
    patch_lines: int,
    slot: dict | None = PASSING_SLOT,
) -> Path:
    run_dir = root / name
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run-verdict.json").write_text(
        json.dumps({"levels": levels, "levels_required": levels_required}),
        encoding="utf-8",
    )
    (run_dir / "verifier_test.json").write_text(
        "[test] cmd: python3 -m pytest -q tests/unit/test_verify_select.py\n"
        "[test] 12 passed in 0.31s\n"
        + json.dumps({"status": "pass", "passed": 12, "failed": 0})
        + "\n",
        encoding="utf-8",
    )
    if slot is not None:
        (run_dir / "certify_terms.json").write_text(
            json.dumps({"discrimination": slot}), encoding="utf-8"
        )
    (run_dir / "regressions.json").write_text(
        json.dumps({"new_failures": []}), encoding="utf-8"
    )
    (run_dir / "model-score.json").write_text(
        json.dumps({"score": model_score}), encoding="utf-8"
    )
    body = "".join(f"+added line {index}\n" for index in range(patch_lines))
    (run_dir / "framework-edit.diff").write_text(
        "--- a/mini_ork/verify/select.py\n"
        "+++ b/mini_ork/verify/select.py\n"
        f"@@ -1,1 +1,{patch_lines} @@\n"
        f"{body}",
        encoding="utf-8",
    )
    return run_dir


def _three_candidates(root: Path):
    a = _write_candidate(
        root,
        "cand-a",
        levels={"target": "PROVEN", "preserve": "PROVEN"},
        levels_required=["target", "preserve"],
        model_score=0.2,
        patch_lines=2,
    )
    b = _write_candidate(
        root,
        "cand-b",
        levels={"target": "PROVEN", "preserve": "PROVEN"},
        levels_required=["target", "preserve"],
        model_score=0.9,
        patch_lines=40,
    )
    c = _write_candidate(
        root,
        "cand-c",
        levels={"target": "PROVEN", "preserve": "REFUTED"},
        levels_required=["target", "preserve"],
        model_score=0.99,
        patch_lines=3,
    )
    matrix = root / "matrix.json"
    matrix.write_text(
        json.dumps(
            {"separates_a": {"cand-a": "passed", "cand-b": "failed", "cand-c": "passed"}}
        ),
        encoding="utf-8",
    )
    return a, b, c, matrix


def test_cli_help_documents_the_options():
    proc = _run_cli("--help")
    assert proc.returncode == 0, proc.stderr
    for option in ("--candidate", "--matrix", "--out"):
        assert option in proc.stdout


def test_cli_rejects_a_candidate_path_that_is_not_a_directory(tmp_path):
    # A mistyped path must fail closed as a usage error, not rank as an
    # evidence-less candidate that could win an all-REFUTED field.
    proc = _run_cli("--candidate", str(tmp_path / "typo"))
    assert proc.returncode == 2, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "not a directory" in proc.stderr
    assert proc.stdout == ""


def test_cli_rejects_duplicate_candidate_ids(tmp_path):
    first = tmp_path / "one" / "out"
    second = tmp_path / "two" / "out"
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    proc = _run_cli("--candidate", str(first), "--candidate", str(second))
    assert proc.returncode == 2, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "duplicate candidate id" in proc.stderr
    assert proc.stdout == ""


def test_smoke_picks_the_execution_first_winner_and_drops_the_refuted(tmp_path):
    a, b, c, matrix = _three_candidates(tmp_path)
    out = tmp_path / "result.json"
    proc = _run_cli(
        "--candidate", str(a),
        "--candidate", str(b),
        "--candidate", str(c),
        "--matrix", str(matrix),
        "--out", str(out),
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    result = _read_result(out)
    assert result["decision"] == "publish"
    assert result["winner"] == "cand-a"
    assert [entry["id"] for entry in result["dropped"]] == ["cand-c"]
    # A beats B on the discrimination vote (and the smaller diff), not the score.
    assert [entry["id"] for entry in result["ranked"]] == ["cand-a", "cand-b"]
    assert result["discriminating_tests"] == 1


def test_smoke_publishes_the_runner_up_when_the_winner_degrades(tmp_path):
    a, b, c, matrix = _three_candidates(tmp_path)
    (a / "run-verdict.json").write_text(
        json.dumps(
            {
                "levels": {"target": "UNVERIFIED", "preserve": "PROVEN"},
                "levels_required": ["target", "preserve"],
            }
        ),
        encoding="utf-8",
    )
    out = tmp_path / "result.json"
    proc = _run_cli(
        "--candidate", str(a),
        "--candidate", str(b),
        "--candidate", str(c),
        "--matrix", str(matrix),
        "--out", str(out),
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    result = _read_result(out)
    assert result["winner"] == "cand-b"
    assert result["decision"] == "publish"


def test_smoke_withholds_when_the_only_candidate_is_not_fully_proven(tmp_path):
    only = _write_candidate(
        tmp_path,
        "cand-only",
        levels={"target": "PROVEN", "preserve": "UNVERIFIED"},
        levels_required=["target", "preserve"],
        model_score=0.5,
        patch_lines=4,
    )
    out = tmp_path / "result.json"
    proc = _run_cli("--candidate", str(only), "--out", str(out))
    assert proc.returncode == 3, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert _read_result(out)["decision"] == "withhold"


def test_smoke_returns_none_when_every_candidate_is_refuted(tmp_path):
    a, b, c, matrix = _three_candidates(tmp_path)
    for run_dir in (a, b, c):
        (run_dir / "run-verdict.json").write_text(
            json.dumps(
                {
                    "levels": {"target": "REFUTED", "preserve": "REFUTED"},
                    "levels_required": ["target", "preserve"],
                }
            ),
            encoding="utf-8",
        )
    out = tmp_path / "result.json"
    proc = _run_cli(
        "--candidate", str(a),
        "--candidate", str(b),
        "--candidate", str(c),
        "--matrix", str(matrix),
        "--out", str(out),
    )
    assert proc.returncode == 1, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    result = _read_result(out)
    assert result["decision"] == "none"
    assert result["winner"] is None
    assert sorted(entry["id"] for entry in result["dropped"]) == [
        "cand-a",
        "cand-b",
        "cand-c",
    ]
