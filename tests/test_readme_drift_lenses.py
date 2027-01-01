"""The README drift panel must only audit text that is on the page.

Root cause this locks down: three of the four lenses were written against
sections that no longer exist in README.md — a 7-axis comparison table
(ROADMAP.md:71-73 records its removal), an architecture diagram, a recipe
table, a v0.3 status section, and 6 arXiv citations of which the README now
carries none. Each such lens either timed out or invented DRIFT against a
deleted section, on every README-touching merge, at about $0.30 a panel.
"""

import importlib.util
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load():
    spec = importlib.util.spec_from_file_location(
        "readme_drift", ROOT / "scripts" / "readme_drift.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rd = _load()


def test_no_lens_audits_the_removed_comparison_table():
    blob = " ".join(rd.LENS_PROMPTS.values()).lower()
    assert "comparison-table" not in blob
    assert "openai agents sdk" not in blob
    assert "langgraph" not in blob


def test_no_lens_audits_removed_citations_or_diagrams():
    blob = " ".join(rd.LENS_PROMPTS.values()).lower()
    for gone in ("arxiv", "nasser", "rajan", "karanam", "architecture diagram", "v0.3"):
        assert gone not in blob, f"lens still references removed content: {gone}"


@pytest.mark.parametrize("lens", sorted(rd.LENS_TARGETS))
def test_every_declared_anchor_exists_in_the_real_readme(lens):
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    missing = [a for a in rd.LENS_TARGETS[lens] if a not in readme]
    assert not missing, f"{lens} targets text not in README.md: {missing}"


def test_all_four_lenses_are_live_on_the_current_readme():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert rd.stale_lenses(readme) == []
    assert len(rd.live_lenses(readme)) == 4


def test_stale_lens_is_detected_when_its_subject_disappears():
    """Simulate the section being deleted again."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    without = readme.replace("Everyday commands", "Commands")
    stale = rd.stale_lenses(without)
    flagged = {entry["lens"] for entry in stale}
    assert "kimi_lens" in flagged
    assert "minimax_lens" in flagged


def test_a_lens_with_no_subject_does_not_run():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    gutted = readme.replace("Everyday commands", "Commands").replace("Learn more", "More")
    live = rd.live_lenses(gutted)
    assert "minimax_lens" not in live
    assert "glm_lens" not in live


def test_dryrun_makes_no_model_call_and_costs_nothing():
    """The decision path must be reachable with zero spend."""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = rd.dryrun()
    payload = json.loads((out.getvalue() or err.getvalue()).strip().splitlines()[-1])
    assert payload["dry_run"] is True
    assert payload["cost_estimate_usd"] == 0
    assert "stale_lenses" in payload and "live_lenses" in payload
    # on a branch whose diff does not touch README.md it must not ask for a panel
    assert payload["verdict"] in {"PANEL_SKIP", "WOULD_ASK_GATEKEEPER"}
    assert rc in (0, 1)


def test_zero_cost_skip_is_emitted_on_stdout(monkeypatch):
    """The pre-push hook runs the gatekeeper with stderr=DEVNULL and reads only
    stdout. A skip written to stderr is invisible to it, so the decision must
    land on stdout like every other verdict."""
    monkeypatch.setattr(rd, "load_secrets", lambda: None)
    monkeypatch.setattr(rd, "git", lambda *a, **k: "" if a[:1] == ("rev-parse",) else "scripts/x.py")
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = rd.gatekeeper()
    assert rc == 1
    payload = json.loads(out.getvalue().strip().splitlines()[-1])
    assert payload["verdict"] == "PANEL_SKIP"
    assert payload["cost_estimate_usd"] == 0
    assert err.getvalue() == ""


def test_dryrun_skips_when_readme_is_untouched(monkeypatch):
    monkeypatch.setattr(rd, "git", lambda *a, **k: "" if a[:1] == ("rev-parse",) else "scripts/x.py")
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = rd.dryrun()
    payload = json.loads((out.getvalue() or err.getvalue()).strip().splitlines()[-1])
    assert payload["verdict"] == "PANEL_SKIP"
    assert payload["readme_changed"] is False
    assert rc == 1
