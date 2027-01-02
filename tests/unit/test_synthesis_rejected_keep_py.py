"""A rejected synthesis is KEPT, renamed next to itself, never deleted.

``rollback_strategy: keep_judge_reports_discard_synthesis`` says the judge
reports are human evidence. The synthesis they feed was *deleted* when
verification failed, which loses the exact document a reviewer would need to see
what the panel produced and why it was rejected. It is now renamed to
``<stem>.rejected<suffix>`` inside the run dir, with a deterministic ``-2``,
``-3`` suffix on collision.

The safety checks are unchanged: a ``source_artifact`` escaping the run dir is
still refused, and an absent synthesis is still reported as "(already absent)".
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

from mini_ork.cli import execute_handlers
from mini_ork.cli.execute_handlers import _handle_rollback

REPO = Path(__file__).resolve().parents[2]


def _hygiene_b():
    path = Path(__file__).resolve().parent / "test_hygiene_b.py"
    spec = importlib.util.spec_from_file_location("_hygiene_b_helpers", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hb = _hygiene_b()


def _recipe_and_outputs():
    recipe_dir = REPO / "recipes" / "audit-judge-panel"
    import yaml

    contract = yaml.safe_load((recipe_dir / "artifact_contract.yaml").read_text(encoding="utf-8")) or {}
    outputs = [str(name) for name in (contract.get("outputs") or [])]
    synthesis = str(contract.get("source_artifact") or "").strip()
    return recipe_dir, outputs, synthesis


def _run(tmp_path, monkeypatch, *, judge_only=False):
    recipe_dir, outputs, synthesis = _recipe_and_outputs()
    run_dir = tmp_path / "runs" / "run-keep"
    run_dir.mkdir(parents=True)
    for name in outputs:
        (run_dir / name).write_text(f"# {name}\n", encoding="utf-8")
    (run_dir / synthesis).write_text("# synthesis body\n", encoding="utf-8")
    hb._reset_run_env(monkeypatch)
    rc, finish = _handle_rollback(hb._rollback_ctx(tmp_path, recipe_dir, run_dir))
    return run_dir, synthesis, outputs, rc, finish


def _rejected(run_dir: Path, synthesis: str) -> Path:
    stem, suffix = synthesis.rsplit(".", 1) if "." in synthesis else (synthesis, "")
    return run_dir / (f"{stem}.rejected.{suffix}" if suffix else f"{stem}.rejected")


# ── R1: kept, with identical bytes, and the original is gone ────────────────


def test_r1_synthesis_is_renamed_not_deleted(tmp_path, monkeypatch, capsys):
    run_dir, synthesis, outputs, rc, finish = _run(tmp_path, monkeypatch)
    body = (run_dir / synthesis).read_text(encoding="utf-8") if (run_dir / synthesis).exists() else None

    kept = _rejected(run_dir, synthesis)
    assert (rc, finish) == (0, "done")
    assert not (run_dir / synthesis).exists(), "the original name must be gone"
    assert kept.is_file(), "the rejected synthesis must still exist"
    assert kept.read_text(encoding="utf-8") == "# synthesis body\n"
    assert body is None

    err = capsys.readouterr().err
    assert "unhandled rollback_strategy" not in err
    assert kept.name in err, "the success line must name the kept file"


def test_r1_nothing_was_destroyed(tmp_path, monkeypatch):
    """Every byte that existed before the rollback still exists after it."""
    run_dir, synthesis, _outputs, _rc, _finish = _run(tmp_path, monkeypatch)
    kept = _rejected(run_dir, synthesis)
    assert kept.read_text(encoding="utf-8") == "# synthesis body\n"


# ── R2: collision is deterministic and leaves the earlier file alone ────────


def test_r2_collision_uses_rejected_2_and_preserves_the_earlier_one(tmp_path, monkeypatch):
    recipe_dir, outputs, synthesis = _recipe_and_outputs()
    run_dir = tmp_path / "runs" / "run-collide"
    run_dir.mkdir(parents=True)
    for name in outputs:
        (run_dir / name).write_text(f"# {name}\n", encoding="utf-8")
    (run_dir / synthesis).write_text("# second rejected synthesis\n", encoding="utf-8")

    first = _rejected(run_dir, synthesis)
    first.write_text("# an earlier rejected synthesis\n", encoding="utf-8")

    hb._reset_run_env(monkeypatch)
    _handle_rollback(hb._rollback_ctx(tmp_path, recipe_dir, run_dir))

    second = first.with_name(first.name.replace(".rejected", ".rejected-2", 1))
    assert first.read_text(encoding="utf-8") == "# an earlier rejected synthesis\n"
    assert second.is_file(), "the colliding synthesis must land at -2"
    assert second.read_text(encoding="utf-8") == "# second rejected synthesis\n"
    assert not (run_dir / synthesis).exists()


# ── R3: absent synthesis is still reported honestly ────────────────────────


def test_r3_absent_synthesis_says_so_and_creates_nothing(tmp_path, monkeypatch, capsys):
    recipe_dir, outputs, synthesis = _recipe_and_outputs()
    run_dir = tmp_path / "runs" / "run-absent"
    run_dir.mkdir(parents=True)
    # `synthesis` is one of `outputs`, so writing them all would create the very
    # file this control is meant to be absent.
    for name in [n for n in outputs if n != synthesis]:
        (run_dir / name).write_text(f"# {name}\n", encoding="utf-8")

    hb._reset_run_env(monkeypatch)
    rc, finish = _handle_rollback(hb._rollback_ctx(tmp_path, recipe_dir, run_dir))

    assert (rc, finish) == (0, "done")
    assert not _rejected(run_dir, synthesis).exists()
    assert "(already absent)" in capsys.readouterr().err


# ── R4: an escaping source_artifact is still refused ───────────────────────


def test_r4_escaping_source_artifact_is_refused(tmp_path, monkeypatch, capsys):
    recipe_dir, outputs, _synthesis = _recipe_and_outputs()
    run_dir = tmp_path / "runs" / "run-escape"
    run_dir.mkdir(parents=True)
    for name in outputs:
        (run_dir / name).write_text(f"# {name}\n", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("# must not move\n", encoding="utf-8")

    monkeypatch.setattr(
        execute_handlers, "_rollback_artifact_contract",
        lambda ctx: {"outputs": outputs, "source_artifact": "../../outside.md"},
    )
    hb._reset_run_env(monkeypatch)
    _handle_rollback(hb._rollback_ctx(tmp_path, recipe_dir, run_dir))

    assert outside.read_text(encoding="utf-8") == "# must not move\n"
    assert not (tmp_path / "outside.rejected.md").exists()
    assert "escapes the run dir" in capsys.readouterr().err


# ── R5: the judge reports and the strategy name are untouched ──────────────


def test_r5_judge_reports_kept_and_strategy_recognised(tmp_path, monkeypatch, capsys):
    run_dir, synthesis, outputs, rc, finish = _run(tmp_path, monkeypatch)
    assert (rc, finish) == (0, "done")
    err = capsys.readouterr().err
    assert "unhandled rollback_strategy" not in err
    assert "keep_judge_reports_discard_synthesis" in err
    for name in [n for n in outputs if n != synthesis]:
        assert (run_dir / name).is_file(), f"judge report {name!r} must be kept"
