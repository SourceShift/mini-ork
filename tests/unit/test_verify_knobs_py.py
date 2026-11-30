"""Unit tests for the shared verification-knob token parser.

``mini_ork/verify/knobs.py`` is the one parser every verification knob reader
delegates to. These tests pin the contract from the kickoff: case-insensitive
stripped token classes, a default for ``None``/blank/unknown, the ``empty=``
override for a three-valued mode, and one ``[knobs]`` warning per
``(name, token)`` per process.

Every test that can warn uses its own knob name and token so the process-wide
seen-set cannot make a warning assertion flake.
"""
from __future__ import annotations

import pytest

from mini_ork.verify import knobs

# ── flag ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("token", ["0", "off", "false", "no", "OFF", "  False "])
def test_flag_reads_off_tokens_as_false(token) -> None:
    assert knobs.flag("MO_KNOBS_UNIT_OFF", token, True) is False


@pytest.mark.parametrize("token", ["1", "on", "true", "yes", "enforce", "TRUE", "  On "])
def test_flag_reads_on_tokens_as_true(token) -> None:
    assert knobs.flag("MO_KNOBS_UNIT_ON", token, False) is True


@pytest.mark.parametrize("raw", [None, "", "   "])
def test_flag_uses_the_default_for_none_and_blank(raw) -> None:
    assert knobs.flag("MO_KNOBS_UNIT_BLANK", raw, True) is True
    assert knobs.flag("MO_KNOBS_UNIT_BLANK", raw, False) is False


def test_flag_unknown_token_uses_default_and_warns(capsys) -> None:
    assert knobs.flag("MO_KNOBS_UNIT_FLAG_UNKNOWN", "definitely-not-a-token", False) is False
    err = capsys.readouterr().err
    assert err.count("[knobs]") == 1, err
    assert "definitely-not-a-token" in err


# ── mode ────────────────────────────────────────────────────────────────────


def test_mode_maps_each_token_class() -> None:
    assert knobs.mode("MO_KNOBS_UNIT_MODE", "0", "shadow") == "off"
    assert knobs.mode("MO_KNOBS_UNIT_MODE", "off", "shadow") == "off"
    assert knobs.mode("MO_KNOBS_UNIT_MODE", "shadow", "off") == "shadow"
    assert knobs.mode("MO_KNOBS_UNIT_MODE", "enforce", "off") == "enforce"
    assert knobs.mode("MO_KNOBS_UNIT_MODE", "1", "off") == "enforce"
    assert knobs.mode("MO_KNOBS_UNIT_MODE", "true", "off") == "enforce"


def test_mode_uses_the_default_for_none() -> None:
    assert knobs.mode("MO_KNOBS_UNIT_MODE_NONE", None, "shadow") == "shadow"
    assert knobs.mode("MO_KNOBS_UNIT_MODE_NONE", None, "off") == "off"
    assert knobs.mode("MO_KNOBS_UNIT_MODE_NONE", None, "enforce") == "enforce"


def test_mode_blank_uses_empty_when_given_else_default() -> None:
    assert knobs.mode("MO_KNOBS_UNIT_MODE_EMPTY", "", "shadow", empty="off") == "off"
    assert knobs.mode("MO_KNOBS_UNIT_MODE_EMPTY", "   ", "shadow", empty="off") == "off"
    assert knobs.mode("MO_KNOBS_UNIT_MODE_EMPTY2", "", "shadow") == "shadow"
    assert knobs.mode("MO_KNOBS_UNIT_MODE_EMPTY2", "   ", "enforce") == "enforce"


def test_mode_unknown_token_uses_default_and_warns(capsys) -> None:
    assert knobs.mode("MO_KNOBS_UNIT_MODE_UNKNOWN", "nope", "shadow") == "shadow"
    err = capsys.readouterr().err
    assert err.count("[knobs]") == 1, err
    assert "nope" in err


# ── the one-warning contract ────────────────────────────────────────────────


def test_warning_is_printed_once_per_name_and_token(capsys) -> None:
    name, token = "MO_KNOBS_UNIT_ONCE", "repeated-unknown"
    knobs.flag(name, token, True)
    first = capsys.readouterr().err
    knobs.flag(name, token, True)
    second = capsys.readouterr().err
    assert first.count("[knobs]") == 1, first
    assert second.count("[knobs]") == 0, second


def test_a_different_unknown_token_warns_again(capsys) -> None:
    name = "MO_KNOBS_UNIT_ONCE"
    knobs.flag(name, "another-unknown", True)
    err = capsys.readouterr().err
    assert err.count("[knobs]") == 1, err
    assert "another-unknown" in err


# ── default-ON audits keep honouring the true tokens ────────────────────────


def test_true_tokens_keep_the_default_on_audits_on() -> None:
    from mini_ork.gates import suite_adequacy
    from mini_ork.verify import levels

    for token in ("true", "on", "yes"):
        assert suite_adequacy.enabled({"MO_SUITE_ADEQUACY": token}) is True, token
        assert levels.enabled({"MO_LEVEL_VECTOR": token}) is True, token
