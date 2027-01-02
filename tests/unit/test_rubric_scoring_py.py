"""Unit tests for mini_ork.gates.rubric_scoring._extract_result_text.

The rubric_prescreen suite (test_rubric_prescreen_py.py) covers the public
helpers, but the internal ``_extract_result_text`` log parser (mirror of
the jq fallbacks formerly at lib/rubric-prescreen.sh lines 126-138) needs
direct coverage. These tests exercise its three extraction strategies in
isolation.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from mini_ork.gates import rubric_prescreen as rp
from mini_ork.gates.rubric_scoring import _extract_result_text


def test_missing_log_returns_empty(tmp_path):
    assert _extract_result_text(str(tmp_path / "nope.log")) == ""


def test_strategy1_top_level_result(tmp_path):
    log = tmp_path / "rubric.log"
    log.write_text(json.dumps({"type": "result", "result": "MODEL OUT"}, separators=(",", ":")) + "\n")
    assert _extract_result_text(str(log)) == "MODEL OUT"


def test_strategy1_prefers_result_over_assistant(tmp_path):
    log = tmp_path / "rubric.log"
    lines = [
        json.dumps({"type": "assistant",
                    "message": {"content": [{"type": "text", "text": "LEGACY"}]}}),
        json.dumps({"type": "result", "result": "PRIMARY"}, separators=(",", ":")),
    ]
    log.write_text("\n".join(lines) + "\n")
    assert _extract_result_text(str(log)) == "PRIMARY"


def test_strategy2_legacy_stream_json_shape(tmp_path):
    log = tmp_path / "rubric.log"
    log.write_text(
        json.dumps({
            "type": "assistant",
            "message": {"content": [
                {"type": "thinking", "thinking": "hmm"},
                {"type": "text", "text": "LEGACY TEXT"},
            ]},
        }) + "\n"
    )
    assert _extract_result_text(str(log)) == "LEGACY TEXT"


def test_unparseable_log_returns_empty(tmp_path):
    log = tmp_path / "rubric.log"
    log.write_text("not json at all\n{'still': 'not json'}\n")
    assert _extract_result_text(str(log)) == ""


def test_reexported_from_rubric_prescreen():
    # The SRP split moved the code but kept the import surface.
    assert rp._extract_result_text is _extract_result_text


# ── per-item salvage when the document does not parse as one object ─────────
#
# The rubric template (prompts/rubric-prescreen.md) asks for
#   {"pass": bool, "score": 0-8, "items": [{"label", "verdict": PASS|FAIL|SKIP, "note"}]}
# with score = number of PASS items. A truncated response used to yield the
# `-1` sentinel and no items at all; now the item-shaped fragments are
# recovered and the fact that they are fragments stays visible.


def test_r1_salvaged_items_produce_a_score_and_say_they_are_salvaged():
    from mini_ork.gates.rubric_scoring import build_parse_error_payload, salvage_items

    text = ('{"pass": false, "score": 4, "items": ['
            '{"label": "tests pass", "verdict": "PASS", "note": "green"},'
            '{"label": "docs updated", "verdict": "FAIL", "note": "no"},'
            '{"label": "no regressions", "verdict": "PASS", "note": "ok"')
    salvaged = salvage_items(text)
    # The third object is cut mid-flight; an unterminated fragment is NOT
    # recovered — inventing a verdict for it is the failure this guards.
    assert [i["label"] for i in salvaged] == ["tests pass", "docs updated"]

    payload = build_parse_error_payload(diag="truncated", salvaged=salvaged)
    assert payload["score"] == 1            # one PASS among the recovered pair
    assert payload["salvaged_items"] is True
    assert payload["parse_error"] is True   # the DOCUMENT still failed
    assert payload["items_salvaged"] == 2
    assert payload["items"] == salvaged


def test_r2_nothing_salvaged_omits_the_score_entirely():
    from mini_ork.gates.rubric_scoring import build_parse_error_payload

    payload = build_parse_error_payload(diag="not even close")
    assert "score" not in payload, "absence is the contract; -1 was a magic number"
    assert payload["items"] == []
    assert payload["parse_error"] is True
    assert payload["parse_error_diagnostic"] == "not even close"


def test_r5_salvage_never_invents_an_item_from_prose():
    """Only template-shaped objects count. Prose that says PASS is not an item."""
    from mini_ork.gates.rubric_scoring import salvage_items

    prose = ('The change FAILS the docs item and PASSES the tests item, so my '
             'verdict is that it should PASS overall.')
    assert salvage_items(prose) == []

    # and an object missing the verdict, or with an unknown verdict, is not one
    assert salvage_items('{"label": "tests pass"}') == []
    assert salvage_items('{"label": "tests pass", "verdict": "MAYBE"}') == []


def test_salvage_keeps_the_first_of_a_repeated_label():
    """A truncated document repeats its last item as it is cut; counting it
    twice would inflate the score by exactly what truncation destroyed."""
    from mini_ork.gates.rubric_scoring import salvage_items

    text = ('{"label": "a", "verdict": "PASS"}'
            '{"label": "a", "verdict": "PASS"}')
    assert len(salvage_items(text)) == 1
