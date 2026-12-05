"""Unit tests for the polyglot hook in ``mini_ork/gates/suite_adequacy.py``.

The polyglot audit is stubbed at ``mutation_engines.audit_polyglot`` so the
shadow/enforce/off semantics are exercised without any engine installed. The
Python audit short-circuits on the no-sources path, so ``test_cmd`` never runs.
"""
from __future__ import annotations

import pytest

import mini_ork.gates.mutation_engines as me
import mini_ork.gates.suite_adequacy as sa

POLY_ENV = "MO_SUITE_ADEQUACY_POLYGLOT"


@pytest.fixture
def js_repo(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.js").write_text("export const x = 1;\n",
                                             encoding="utf-8")
    return tmp_path


def _polyglot_result(mode="shadow"):
    return {
        "verdict": "INADEQUATE",
        "reason": "score 0.25 < 0.6",
        "score": 0.25,
        "killed": 1,
        "survived": 3,
        "invalid": 0,
        "engines": [{"engine": "stryker", "status": "MEASURED"}],
        "mode": mode,
    }


def _must_not_be_called(*args, **kwargs):
    raise AssertionError("audit_polyglot must not be called")


def test_shadow_records_polyglot_and_keeps_verdict(js_repo, monkeypatch):
    monkeypatch.delenv(POLY_ENV, raising=False)
    baseline = sa.audit_suite(str(js_repo), "true", ["src/app.js"])
    assert baseline["verdict"] == "NOT_APPLICABLE"
    assert baseline["reason"].startswith("no-sources")

    monkeypatch.setattr(me, "audit_polyglot",
                        lambda *a, **k: _polyglot_result("shadow"))
    result = sa.audit_suite(str(js_repo), "true", ["src/app.js"],
                            base_ref="HEAD")

    assert result["polyglot"]["verdict"] == "INADEQUATE"
    assert result["polyglot"]["score"] == 0.25
    assert result["verdict"] == baseline["verdict"]
    assert result["reason"] == baseline["reason"]
    assert result["score"] == baseline["score"]


@pytest.mark.parametrize("token", ["1", "enforce"])
def test_enforce_replaces_verdict_reason_score(js_repo, monkeypatch, token):
    monkeypatch.setenv(POLY_ENV, token)
    monkeypatch.setattr(me, "audit_polyglot",
                        lambda *a, **k: _polyglot_result("enforce"))
    result = sa.audit_suite(str(js_repo), "true", ["src/app.js"],
                            base_ref="HEAD")
    assert result["verdict"] == "INADEQUATE"
    assert result["reason"] == "score 0.25 < 0.6"
    assert result["score"] == 0.25
    assert result["polyglot"]["verdict"] == "INADEQUATE"


def test_none_polyglot_result_attaches_nothing(js_repo, monkeypatch):
    monkeypatch.delenv(POLY_ENV, raising=False)
    monkeypatch.setattr(me, "audit_polyglot", lambda *a, **k: None)
    result = sa.audit_suite(str(js_repo), "true", ["src/app.js"],
                            base_ref="HEAD")
    assert "polyglot" not in result
    assert result["verdict"] == "NOT_APPLICABLE"


@pytest.mark.parametrize("token", [None, "1", "enforce", "0", "off"])
def test_no_base_ref_is_byte_identical(js_repo, monkeypatch, token):
    if token is None:
        monkeypatch.delenv(POLY_ENV, raising=False)
    else:
        monkeypatch.setenv(POLY_ENV, token)
    baseline = sa.audit_suite(str(js_repo), "true", ["src/app.js"])
    monkeypatch.setattr(me, "audit_polyglot", _must_not_be_called)
    result = sa.audit_suite(str(js_repo), "true", ["src/app.js"])
    assert result == baseline
    result = sa.audit_suite(str(js_repo), "true", ["src/app.js"],
                            base_ref=None)
    assert result == baseline


@pytest.mark.parametrize("token", ["0", "off"])
def test_off_with_base_ref_is_byte_identical(js_repo, monkeypatch, token):
    monkeypatch.setenv(POLY_ENV, token)
    baseline = sa.audit_suite(str(js_repo), "true", ["src/app.js"])
    monkeypatch.setattr(me, "audit_polyglot", _must_not_be_called)
    result = sa.audit_suite(str(js_repo), "true", ["src/app.js"],
                            base_ref="HEAD")
    assert result == baseline
    assert "polyglot" not in result


def test_raising_polyglot_audit_is_recorded_not_raised(js_repo, monkeypatch):
    monkeypatch.delenv(POLY_ENV, raising=False)

    def boom(*args, **kwargs):
        raise RuntimeError("engine harness exploded")

    monkeypatch.setattr(me, "audit_polyglot", boom)
    result = sa.audit_suite(str(js_repo), "true", ["src/app.js"],
                            base_ref="HEAD")
    assert result["verdict"] == "NOT_APPLICABLE"
    assert result["polyglot"]["verdict"] == "UNVERIFIED"
    assert result["polyglot"]["reason"].startswith("harness-error:")


def test_audit_suite_passes_sources_base_ref_and_knobs(js_repo, monkeypatch):
    monkeypatch.delenv(POLY_ENV, raising=False)
    calls = []

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return _polyglot_result("shadow")

    monkeypatch.setattr(me, "audit_polyglot", spy)
    sa.audit_suite(str(js_repo), "true", ["src/app.js"],
                   base_ref="feature-branch", min_score=0.7, timeout_s=123.0)

    assert len(calls) == 1
    args, kwargs = calls[0]
    assert str(args[0]) == str(js_repo)
    assert list(args[1]) == ["src/app.js"]
    assert args[2] == "feature-branch"
    assert kwargs["min_score"] == 0.7
    assert kwargs["timeout_s"] == 123.0


def test_non_no_sources_not_applicable_skips_polyglot(tmp_path, monkeypatch):
    # An empty .py file yields too-few-sites, not no-sources.
    (tmp_path / "tiny.py").write_text("", encoding="utf-8")
    monkeypatch.delenv(POLY_ENV, raising=False)
    monkeypatch.setattr(me, "audit_polyglot", _must_not_be_called)
    result = sa.audit_suite(str(tmp_path), "true", ["tiny.py"],
                            base_ref="HEAD")
    assert result["verdict"] == "NOT_APPLICABLE"
    assert not result["reason"].startswith("no-sources")
    assert "polyglot" not in result
