"""Unit tests for the reply-repair round and the early secure-tier refusals.

Covers every Done-When item of the "repair unparseable replies; refuse secure
`--yes` before spending" kickoff, hermetically: the dispatch seam is a scripted
fake and no CLI test may reach a real provider (a tripwire asserts that).

Kept separate from ``test_recipe_builder_py.py`` so the new contract has its own
file; the helpers below are intentionally local copies so the two files never
import from each other.
"""

from __future__ import annotations

import io
import json

import pytest
import yaml

import mini_ork.dispatch.providers as providers
import mini_ork.recipe_builder as rb
from mini_ork.cli import recipes as cli


LANES_FULL = {
    "planner": "fam-planner",
    "researcher": "fam-research",
    "reviewer": "fam-review",
}


def make_home(tmp_path, tier=None, name="home"):
    home = tmp_path / name
    (home / "config").mkdir(parents=True, exist_ok=True)
    (home / "config" / "agents.yaml").write_text(
        yaml.safe_dump({"lanes": LANES_FULL}), encoding="utf-8"
    )
    if tier is not None:
        (home / "config" / "recipe-builder.yaml").write_text(
            "tier: %s\n" % tier, encoding="utf-8"
        )
    return home


def spec_with(spec_id="repair-demo"):
    return {
        "id": spec_id,
        "description": "Repair test recipe: audit the named input.",
        "keywords": ["repair", "audit"],
        "input": "The path of the file to audit.",
        "steps": [
            {
                "id": "analyzer",
                "type": "researcher",
                "role": "researcher",
                "instructions": "Read the named file and list findings.",
            },
            {
                "id": "check_out",
                "type": "verifier",
                "check": "test -f out.md",
                "after": ["analyzer"],
            },
            {
                "id": "critic",
                "type": "reviewer",
                "role": "reviewer",
                "instructions": "Review the findings; emit a verdict.",
                "after": ["analyzer", "check_out"],
            },
        ],
        "publish": False,
        "rollback_on_failure": False,
    }


def reply_spec(spec=None):
    return json.dumps({"spec": spec if spec is not None else spec_with()})


class FakeDispatch:
    """Scripted model seam. A string reply is (ok, text, cost, error)."""

    def __init__(self, script, cost=0.01):
        self._script = list(script)
        self.cost = cost
        self.calls = []

    def __call__(self, lane, prompt):
        self.calls.append((lane, prompt))
        if not self._script:
            raise AssertionError("unexpected extra model dispatch")
        item = self._script.pop(0)
        if isinstance(item, tuple):
            return item
        return (True, str(item), self.cost, "")


class _FakeTTY(io.StringIO):
    def isatty(self):
        return True


@pytest.fixture(autouse=True)
def no_real_provider(monkeypatch):
    """Every test in this file is hermetic: a real dispatch is a hard failure."""
    monkeypatch.setattr(
        providers,
        "dispatch_model",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("reached real dispatch_model")
        ),
    )


# ─── reply repair in build_recipe ───────────────────────────────────────────


def test_repair_recovers_from_unparseable_reply(tmp_path):
    """Done When 1: prose reply then valid spec ends drafted, 2 calls."""
    home = make_home(tmp_path)
    spec = spec_with()
    fake = FakeDispatch(["here you go: not json", reply_spec(spec)])

    result = rb.build_recipe(home, "a flow", lane="fam-x", dispatch=fake)

    assert result.status == "drafted"
    assert result.model_calls == 2
    assert result.spec == spec
    assert len(fake.calls) == 2
    assert "reply was not valid JSON" in fake.calls[1][1]
    assert "here you go: not json" in fake.calls[1][1]  # bad reply is quoted back
    assert result.cost_usd == pytest.approx(0.02)


def test_repair_quotes_bad_reply_capped_at_2000_and_no_previous_spec(tmp_path):
    """Done When 1: at most 2,000 chars quoted, under a marked heading."""
    home = make_home(tmp_path)
    bad = "A" * 2000 + "B" * 600
    fake = FakeDispatch([bad, reply_spec()])

    result = rb.build_recipe(home, "a flow", lane="fam-x", dispatch=fake)

    assert result.status == "drafted"
    repair_prompt = fake.calls[1][1]
    assert "reply was not valid JSON" in repair_prompt
    assert "BEGIN PREVIOUS REPLY" in repair_prompt
    assert "A" * 40 in repair_prompt
    assert "B" * 10 not in repair_prompt
    assert "truncated at 2000 characters" in repair_prompt
    # A parse repair has no spec to show.
    assert "Your previous spec was rejected" not in repair_prompt


def test_budget_exhausted_returns_invalid_with_parse_finding(tmp_path):
    """Done When 2: always-non-JSON ends invalid after 1 + max_repair_rounds."""
    home = make_home(tmp_path)
    fake = FakeDispatch(["no json here"] * 3)

    result = rb.build_recipe(
        home, "a flow", lane="fam-x", max_repair_rounds=2, dispatch=fake
    )

    assert result.status == "invalid"
    assert result.model_calls == 3
    assert len(fake.calls) == 3
    assert result.cost_usd == pytest.approx(0.03)
    msgs = [str(f.get("msg", "")) for f in result.findings]
    assert any("reply was not valid JSON" in m for m in msgs), msgs


def test_parse_repair_shares_the_repair_budget(tmp_path):
    """A parse repair and a spec repair draw from the same max_repair_rounds."""
    home = make_home(tmp_path)
    # Round 1 burns the single budget on an unparseable reply; round 2 parses
    # but is schema-invalid, and the shared budget is already spent.
    fake = FakeDispatch(["<<not json>>", json.dumps({"spec": {"id": "x"}})])

    result = rb.build_recipe(
        home, "a flow", lane="fam-x", max_repair_rounds=1, dispatch=fake
    )

    assert result.status == "invalid"
    assert result.model_calls == 2


def test_both_keys_reply_repaired_same_way(tmp_path):
    """Done When 3: a reply with both questions and spec is a repair round."""
    home = make_home(tmp_path)
    both = json.dumps({"questions": ["What input?"], "spec": spec_with()})
    fake = FakeDispatch([both, reply_spec()])

    result = rb.build_recipe(home, "a flow", lane="fam-x", dispatch=fake)

    assert result.status == "drafted"
    assert result.model_calls == 2
    assert "reply was not valid JSON" in fake.calls[1][1]
    assert "both" in fake.calls[1][1]


def test_build_recipe_never_raises_builder_reply_error(tmp_path):
    """Done When 1/2: parse_reply still raises, build_recipe does not."""
    home = make_home(tmp_path)
    # parse_reply keeps its contract…
    with pytest.raises(rb.BuilderReplyError):
        rb.parse_reply("not json")
    # …but build_recipe turns it into an invalid result.
    result = rb.build_recipe(
        home, "a flow", lane="fam-x", max_repair_rounds=1,
        dispatch=FakeDispatch(["nope", "still nope"]),
    )
    assert result.status == "invalid"


# ─── CLI: early secure-tier refusals, zero model calls ─────────────────────


def _patch_zero_dispatch(monkeypatch):
    """Count build_recipe invocations; make reaching the builder a failure."""
    calls = {"build_recipe": 0}

    def fake_build(*args, **kwargs):
        calls["build_recipe"] += 1
        return rb.BuildResult(status="drafted", spec={}, draft={})

    monkeypatch.setattr(cli, "build_recipe", fake_build)
    monkeypatch.setattr(rb, "build_recipe", fake_build)
    return calls


def test_secure_yes_early_refused_before_dispatch(tmp_path, capsys, monkeypatch):
    """Done When 4: secure --commit --yes exits 2 with zero model calls."""
    home = make_home(tmp_path, tier="secure")
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    calls = _patch_zero_dispatch(monkeypatch)

    rc = cli.main(["new", "a flow", "--commit", "--yes"])

    assert rc == 2
    assert calls["build_recipe"] == 0
    err = capsys.readouterr().err
    assert "secure tier commits need a typed confirmation; drop --yes" in err


def test_secure_nontty_early_refused_before_dispatch(tmp_path, capsys, monkeypatch):
    """Done When 5: secure --commit without a TTY exits 1, zero model calls."""
    home = make_home(tmp_path, tier="secure")
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    calls = _patch_zero_dispatch(monkeypatch)

    rc = cli.main(["new", "a flow", "--commit"])

    assert rc == 1
    assert calls["build_recipe"] == 0
    err = capsys.readouterr().err
    assert "secure tier commits need an interactive terminal" in err


def test_invalid_tier_exits_2_before_dispatch(tmp_path, capsys, monkeypatch):
    """Done When 6: an unknown tier exits 2 with zero model calls, even no commit."""
    home = make_home(tmp_path)
    (home / "config" / "recipe-builder.yaml").write_text(
        "tier: sometimes\n", encoding="utf-8"
    )
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    calls = _patch_zero_dispatch(monkeypatch)

    assert cli.main(["new", "a flow", "--commit", "--yes"]) == 2
    assert cli.main(["new", "a flow"]) == 2
    assert calls["build_recipe"] == 0
    assert "tier" in capsys.readouterr().err


def test_simple_tier_yes_still_drafts_and_commits(tmp_path, monkeypatch):
    """Done When 7: the simple tier's --commit --yes is unchanged."""
    home = make_home(tmp_path, tier="simple")
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    spec = spec_with("simple-commit-demo")
    monkeypatch.setattr(rb, "_default_dispatch", FakeDispatch([reply_spec(spec)]))

    rc = cli.main(["new", "a flow", "--lane", "fam-x", "--commit", "--yes"])

    assert rc == 0
    assert (home / "recipes" / spec["id"] / "workflow.yaml").is_file()


def test_cli_parse_exhaustion_exits_1_not_2(tmp_path, capsys, monkeypatch):
    """Done When 2: an unrepaired parse error is `invalid` (exit 1), not usage."""
    home = make_home(tmp_path)
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    monkeypatch.setattr(
        rb, "_default_dispatch",
        FakeDispatch(["no json at all", "still not json", "nope, prose again"]),
    )

    rc = cli.main(["new", "a flow", "--lane", "fam-x"])

    assert rc == 1
    assert "reply was not valid JSON" in capsys.readouterr().out
