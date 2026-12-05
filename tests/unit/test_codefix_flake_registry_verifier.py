"""Unit tests for the flake-registry wiring in the code-fix test verifier.

The verifier is driven in-process with ``_run_replay_check`` stubbed to a
passing replay and ``run_suite`` stubbed green; adequacy and certify are off so
the payload reflects the replay decision alone. This mirrors how
``tests/unit/test_replay_antigaming.py`` drives the same verifier.
"""
from __future__ import annotations

import importlib
import importlib.util
import itertools
import json
import re
from pathlib import Path

from mini_ork.verify import flake_registry

REPO_ROOT = Path(__file__).resolve().parents[2]
VERIFIER_PATH = REPO_ROOT / "recipes" / "code-fix" / "verifiers" / "test.py"
_MODULE_NAMES = itertools.count()


def _load_verifier():
    """A fresh instance of the verifier module (env is read at its import)."""
    name = f"_codefix_flake_verifier_{next(_MODULE_NAMES)}"
    spec = importlib.util.spec_from_file_location(name, VERIFIER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _prepare(monkeypatch, tmp_path, *, flake_mode=None, home=True):
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.chdir(scratch)
    if home:
        monkeypatch.setenv("MINI_ORK_HOME", str(home_dir))
    else:
        monkeypatch.delenv("MINI_ORK_HOME", raising=False)
    monkeypatch.setenv("MINI_ORK_RUN_ID", "spec-run")
    monkeypatch.setenv("MINI_ORK_TEST_CMD", "python3 -m pytest -q")
    monkeypatch.setenv("MO_SUITE_ADEQUACY", "0")
    monkeypatch.setenv("MO_CODEFIX_CERTIFY", "0")
    for knob in ("MO_CODEFIX_REPLAY", "MO_FLAKE_REGISTRY",
                 "MO_FLAKE_REGISTRY_MIN", "MINI_ORK_RUN_DIR"):
        monkeypatch.delenv(knob, raising=False)
    if flake_mode is not None:
        monkeypatch.setenv("MO_FLAKE_REGISTRY", flake_mode)
    return home_dir, scratch


def _drive(mod, capsys, overlap, flaky):
    """Run the verifier's main() against a stubbed passing replay."""
    mod._run_replay_check = lambda: {
        "passed": True,
        "replay": {"overlap": list(overlap), "flaky": list(flaky)},
    }
    mod.run_suite = lambda log, env=None: 0
    rc = mod.main()
    out = capsys.readouterr().out
    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert lines, "verifier printed no payload"
    return rc, json.loads(lines[-1])


def _seed(home, repo, flaky, observed, run_id="seed"):
    return flake_registry.record(repo, flaky=flaky, observed=observed,
                                 run_id=run_id,
                                 environ={"MINI_ORK_HOME": str(home)})


def test_env_vars_documented_in_header_comment_block():
    header = VERIFIER_PATH.read_text().split("from __future__")[0]
    assert re.search(r"MO_FLAKE_REGISTRY\b", header)
    assert "MO_FLAKE_REGISTRY_MIN" in header


def test_shadow_full_flaky_overlap_passes_unchanged_with_would_block(
        tmp_path, monkeypatch, capsys):
    home, scratch = _prepare(monkeypatch, tmp_path)
    mod = _load_verifier()
    rc, control = _drive(mod, capsys, overlap=["t::a", "t::b"], flaky=[])
    assert rc == 0
    assert control["pass"] is True
    assert control["flake_registry"]["would_block"] is False
    _seed(home, scratch, flaky=["t::a", "t::b"], observed=["t::a", "t::b"])
    rc2, payload = _drive(mod, capsys, overlap=["t::a", "t::b"], flaky=[])
    assert rc2 == 0
    assert payload["pass"] is True
    frk = payload["flake_registry"]
    assert frk["would_block"] is True
    assert frk["mode"] == "shadow"
    assert frk["known_flaky"] == ["t::a", "t::b"]
    assert frk["recorded"] is True
    strip = lambda p: {k: v for k, v in p.items() if k != "flake_registry"}  # noqa: E731
    assert strip(payload) == strip(control)


def test_enforce_full_flaky_overlap_abstains_with_flag(
        tmp_path, monkeypatch, capsys):
    home, scratch = _prepare(monkeypatch, tmp_path, flake_mode="enforce")
    _seed(home, scratch, flaky=["t::a", "t::b"], observed=["t::a", "t::b"])
    mod = _load_verifier()
    rc, payload = _drive(mod, capsys, overlap=["t::a", "t::b"], flaky=[])
    assert rc == 0
    assert payload["pass"] is False
    assert payload["status"] == "unverified"
    assert payload.get("flake_registry_unverified") is True
    assert "overlap rests only on tests with a flake history" in payload["error_summary"]
    assert "t::a" in payload["error_summary"]
    assert "t::b" in payload["error_summary"]
    assert payload["replay"]["overlap"] == ["t::a", "t::b"]
    assert payload["flake_registry"]["would_block"] is True


def test_partly_flaky_overlap_never_blocks_in_either_mode(
        tmp_path, monkeypatch, capsys):
    home, scratch = _prepare(monkeypatch, tmp_path, flake_mode="enforce")
    _seed(home, scratch, flaky=["t::a"], observed=["t::a", "t::b"])
    mod = _load_verifier()
    rc, payload = _drive(mod, capsys, overlap=["t::a", "t::b"], flaky=[])
    assert rc == 0
    assert payload["pass"] is True
    assert "flake_registry_unverified" not in payload
    assert "flake history" not in payload["error_summary"]
    assert payload["flake_registry"]["would_block"] is False
    assert payload["flake_registry"]["known_flaky"] == ["t::a"]
    monkeypatch.setenv("MO_FLAKE_REGISTRY", "shadow")
    rc2, payload2 = _drive(mod, capsys, overlap=["t::a", "t::b"], flaky=[])
    assert rc2 == 0
    assert payload2["pass"] is True
    assert payload2["flake_registry"]["would_block"] is False


def test_off_mode_no_key_no_file_and_payload_byte_identical(
        tmp_path, monkeypatch, capsys):
    home, _scratch = _prepare(monkeypatch, tmp_path, flake_mode="0")
    mod = _load_verifier()
    rc, off_payload = _drive(mod, capsys, overlap=["t::a", "t::b"], flaky=[])
    assert rc == 0
    assert off_payload["pass"] is True
    assert "flake_registry" not in off_payload
    regdir = home / "flake-registry"
    assert (list(regdir.glob("*.json")) if regdir.exists() else []) == []
    monkeypatch.delenv("MO_FLAKE_REGISTRY")
    rc2, shadow_payload = _drive(mod, capsys, overlap=["t::a", "t::b"], flaky=[])
    assert rc2 == 0
    assert "flake_registry" in shadow_payload
    assert {k: v for k, v in shadow_payload.items() if k != "flake_registry"} \
        == off_payload
    assert [k for k in shadow_payload if k != "flake_registry"] == list(off_payload)


def test_replay_listing_flaky_ids_records_them(tmp_path, monkeypatch, capsys):
    home, scratch = _prepare(monkeypatch, tmp_path)
    mod = _load_verifier()
    rc, payload = _drive(mod, capsys, overlap=["t::flaky1", "t::stable"],
                         flaky=["t::flaky1"])
    assert rc == 0
    assert payload["pass"] is True
    assert payload["flake_registry"]["recorded"] is True
    path = Path(flake_registry.registry_path(scratch,
                                             {"MINI_ORK_HOME": str(home)}))
    disk = json.loads(path.read_text())
    flaky_entry = disk["tests"]["t::flaky1"]
    assert flaky_entry["flaky_count"] == 1
    assert flaky_entry["observed"] >= 1
    assert "spec-run" in flaky_entry["runs"]
    assert disk["tests"]["t::stable"]["flaky_count"] == 0
    assert disk["tests"]["t::stable"]["observed"] == 1


def test_payload_flake_registry_key_shape_and_position(
        tmp_path, monkeypatch, capsys):
    _prepare(monkeypatch, tmp_path)
    mod = _load_verifier()
    rc, payload = _drive(mod, capsys, overlap=["t::a"], flaky=[])
    assert rc == 0
    frk = payload["flake_registry"]
    assert set(frk) == {"mode", "recorded", "known_flaky", "would_block"}
    assert frk["mode"] == "shadow"
    assert isinstance(frk["recorded"], bool)
    assert isinstance(frk["would_block"], bool)
    assert frk["known_flaky"] == []
    assert list(payload)[-1] == "flake_registry"


def test_unconfigured_home_is_never_an_error_for_the_verifier(
        tmp_path, monkeypatch, capsys):
    _prepare(monkeypatch, tmp_path, home=False)
    mod = _load_verifier()
    rc, payload = _drive(mod, capsys, overlap=["t::a", "t::b"], flaky=["t::a"])
    assert rc == 0
    assert payload["pass"] is True
    assert payload["flake_registry"]["would_block"] is False
