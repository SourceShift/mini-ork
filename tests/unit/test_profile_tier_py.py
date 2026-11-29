"""The profile tier's declaration parser must fail closed.

``mini_ork.profile`` promises, in its own docstring, "Fail closed ... a clear
error, not a silent fall-through to built-in defaults that happen to look
similar." ``required.all`` honoured that from the start; ``required.any_of`` did
not — a bare string or a dict was iterated and every entry dropped, and an empty
inner list was appended and later indexed as ``group[0]`` by
``mini_ork.doctor``, raising IndexError.

Both shapes mean the same thing in practice: a tier declares a knob it needs,
and ``mini-ork doctor`` reports nothing missing. These pin the refusal.
"""
from __future__ import annotations

import os

import pytest

from mini_ork.profile import ProfileError, required

ANY_OF_CASES = [
    pytest.param("any_of: MINI_ORK_TOKEN\n", id="bare-string"),
    pytest.param("any_of: {group: [MINI_ORK_TOKEN]}\n", id="mapping"),
    pytest.param("any_of: [MINI_ORK_TOKEN]\n", id="flat-list"),
    pytest.param("any_of: [[]]\n", id="empty-group"),
    pytest.param("any_of: [[MINI_ORK_TOKEN], 7]\n", id="int-entry"),
]


def _profile(tmp_path, body: str) -> str:
    """Write ``config/profile.simple.yaml`` under ``tmp_path`` and return the root."""
    config = tmp_path / "config"
    config.mkdir()
    (config / "profile.simple.yaml").write_text(body, encoding="utf-8")
    return os.fspath(tmp_path)


@pytest.mark.parametrize("body", ANY_OF_CASES)
def test_malformed_any_of_is_refused_not_dropped(tmp_path, body):
    root = _profile(tmp_path, "required:\n  " + body)
    with pytest.raises(ProfileError, match="required.any_of"):
        required("simple", root)


def test_well_formed_any_of_still_parses(tmp_path):
    root = _profile(
        tmp_path,
        "required:\n"
        "  any_of:\n"
        "    - [MINI_ORK_TOKEN, MINI_ORK_API_KEY]\n"
        "    - [ANTHROPIC_API_KEY]\n",
    )
    singles, groups = required("simple", root)
    assert singles == []
    assert groups == [["MINI_ORK_TOKEN", "MINI_ORK_API_KEY"], ["ANTHROPIC_API_KEY"]]


def test_absent_any_of_is_an_empty_group_list(tmp_path):
    root = _profile(tmp_path, "required:\n  all: [MINI_ORK_PROFILE]\n")
    singles, groups = required("simple", root)
    assert singles == [("MINI_ORK_PROFILE", "")]
    assert groups == []


def test_required_block_that_is_not_a_mapping_is_refused(tmp_path):
    root = _profile(tmp_path, "required:\n  - MINI_ORK_PROFILE\n")
    with pytest.raises(ProfileError, match="required must be a mapping"):
        required("simple", root)
