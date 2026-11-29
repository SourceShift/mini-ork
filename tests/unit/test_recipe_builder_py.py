"""Unit tests for the plain-language recipe builder (`mini_ork/recipe_builder.py`
and its `mini-ork recipes new` subcommand).

Every test is hermetic: the dispatch seam is a scripted fake, and the CLI tests
patch ``build_recipe`` / ``commit_draft`` / ``_run_dry_test`` so no provider is
ever reached. The blind acceptance suite under the run directory exercises the
same contract independently; these tests pin the pieces that are easiest to
regress in isolation.
"""

from __future__ import annotations

import dataclasses
import io
import json

import pytest
import yaml

import mini_ork.recipe_author as ra
import mini_ork.recipe_builder as rb
from mini_ork.cli import recipes as cli


LANES_FULL = {
    "planner": "fam-planner",
    "researcher": "fam-research",
    "reviewer": "fam-review",
}
LANES_NO_PLANNER = {
    "researcher": "fam-research",
    "reviewer": "fam-review",
}


def make_home(tmp_path, lanes=None, tier=None, name="home"):
    home = tmp_path / name
    (home / "config").mkdir(parents=True, exist_ok=True)
    (home / "config" / "agents.yaml").write_text(
        yaml.safe_dump({"lanes": lanes if lanes is not None else LANES_FULL}),
        encoding="utf-8",
    )
    if tier is not None:
        (home / "config" / "recipe-builder.yaml").write_text(
            "tier: %s\n" % tier, encoding="utf-8"
        )
    return home


def spec_with(checks=("test -f out.md",), spec_id="grep-audit-flow"):
    steps = [
        {
            "id": "analyzer",
            "type": "researcher",
            "role": "researcher",
            "instructions": "Read the named files and list findings.",
        }
    ]
    for i, check in enumerate(checks):
        steps.append(
            {
                "id": "check_%d" % i,
                "type": "verifier",
                "check": check,
                "after": ["analyzer"],
            }
        )
    steps.append(
        {
            "id": "critic",
            "type": "reviewer",
            "role": "reviewer",
            "instructions": "Review the findings; emit a verdict.",
            "after": ["analyzer"] + ["check_%d" % i for i in range(len(checks))],
        }
    )
    return {
        "id": spec_id,
        "description": "Audit the named input and report findings.",
        "keywords": ["audit"],
        "input": "The path of the file to audit.",
        "steps": steps,
        "publish": False,
        "rollback_on_failure": False,
    }


def invalid_spec():
    """Schema-valid, semantically broken: `after` names an unknown id."""
    spec = spec_with(("test -f x.md",), spec_id="broken-flow")
    spec["steps"][1]["after"] = ["ghost"]
    return spec


def reply_spec(spec):
    return json.dumps({"spec": spec})


class FakeDispatch:
    def __init__(self, script):
        self._script = list(script)
        self.calls = []

    def __call__(self, lane, prompt):
        self.calls.append((lane, prompt))
        item = self._script.pop(0)
        if isinstance(item, dict):
            return (
                bool(item.get("ok", True)),
                item.get("text", ""),
                float(item.get("cost", 0.01)),
                item.get("error", ""),
            )
        return (True, str(item), 0.01, "")


# ─── parse_reply ─────────────────────────────────────────────────────────────


def test_parse_reply_raw_fenced_and_prose():
    assert rb.parse_reply('{"spec": {"id": "x"}}') == {"spec": {"id": "x"}}
    fenced = "```json\n" + json.dumps({"questions": ["What input?"]}) + "\n```"
    assert rb.parse_reply(fenced) == {"questions": ["What input?"]}
    prose = "Here you go:\n" + reply_spec(spec_with()) + "\nThanks."
    assert rb.parse_reply(prose)["spec"]["id"] == "grep-audit-flow"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "no json here",
        '{"spec": {"id": "x"}, "questions": ["q?"]}',
        '{"unrelated": true}',
        '["a", "b"]',
        "not json { broken",
    ],
)
def test_parse_reply_rejects_malformed(text):
    with pytest.raises(rb.BuilderReplyError):
        rb.parse_reply(text)


# ─── build_prompt ────────────────────────────────────────────────────────────


def test_build_prompt_carries_guide_answers_and_constraints(tmp_path):
    home = make_home(tmp_path)
    guide = ra.guide(home)
    prompt = rb.build_prompt("watch a folder", guide, [("What input?", "a path")])
    assert "watch a folder" in prompt
    assert '"spec_schema"' in prompt
    assert "What input?" in prompt and "a path" in prompt
    lower = prompt.lower()
    assert "network" in lower
    assert "verifier, reviewer, or eval" in prompt
    assert "questions" in lower and "spec" in lower


def test_build_prompt_repair_mode_carries_findings_and_previous_spec(tmp_path):
    home = make_home(tmp_path)
    broken = invalid_spec()
    errors = [f for f in ra.validate_spec(broken, home) if f["sev"] == "error"]
    prompt = rb.build_prompt(
        "a flow", ra.guide(home), [], findings=errors, previous_spec=broken
    )
    for finding in errors:
        assert finding["msg"] in prompt
    assert "broken-flow" in prompt


# ─── BuildResult ─────────────────────────────────────────────────────────────


def test_build_result_fields():
    names = {f.name for f in dataclasses.fields(rb.BuildResult)}
    assert {
        "status",
        "questions",
        "spec",
        "draft",
        "findings",
        "risky",
        "cost_usd",
        "model_calls",
    } <= names


# ─── build_recipe ────────────────────────────────────────────────────────────


def test_build_recipe_drafted_first_call(tmp_path):
    home = make_home(tmp_path)
    spec = spec_with()
    fake = FakeDispatch([reply_spec(spec)])
    result = rb.build_recipe(home, "check my markdown", lane="fam-x", dispatch=fake)
    assert result.status == "drafted"
    assert result.model_calls == 1
    assert result.draft is not None and result.draft["ok"] is True
    assert (home / "recipe-drafts" / spec["id"]).is_dir()
    assert result.risky == []
    assert result.cost_usd == pytest.approx(0.01)


def test_build_recipe_question_round_with_ask(tmp_path):
    home = make_home(tmp_path)
    fake = FakeDispatch(
        [
            json.dumps({"questions": ["What input?"]}),
            reply_spec(spec_with()),
        ]
    )
    asked = []

    def ask(question):
        asked.append(question)
        return "a path"

    result = rb.build_recipe(home, "a flow", lane="fam-x", ask=ask, dispatch=fake)
    assert result.status == "drafted"
    assert asked == ["What input?"]
    assert len(fake.calls) == 2
    assert "What input?" in fake.calls[1][1]
    assert "a path" in fake.calls[1][1]


def test_build_recipe_needs_answers_without_ask(tmp_path):
    home = make_home(tmp_path)
    fake = FakeDispatch([json.dumps({"questions": ["What input?"]})])
    result = rb.build_recipe(home, "a flow", lane="fam-x", dispatch=fake)
    assert result.status == "needs_answers"
    assert result.questions == ["What input?"]
    assert result.model_calls == 1


def test_build_recipe_repairs_invalid_spec(tmp_path):
    home = make_home(tmp_path)
    broken = invalid_spec()
    errors = [f for f in ra.validate_spec(broken, home) if f["sev"] == "error"]
    fake = FakeDispatch([reply_spec(broken), reply_spec(spec_with())])
    result = rb.build_recipe(home, "a flow", lane="fam-x", dispatch=fake)
    assert result.status == "drafted"
    assert len(fake.calls) == 2
    for finding in errors:
        assert finding["msg"] in fake.calls[1][1]


@pytest.mark.parametrize("max_repair_rounds", [1, 2])
def test_build_recipe_invalid_after_repair_budget(tmp_path, max_repair_rounds):
    home = make_home(tmp_path)
    fake = FakeDispatch([reply_spec(invalid_spec())] * 10)
    result = rb.build_recipe(
        home,
        "a flow",
        lane="fam-x",
        max_repair_rounds=max_repair_rounds,
        dispatch=fake,
    )
    assert result.status == "invalid"
    assert len(fake.calls) == 1 + max_repair_rounds
    assert any(f.get("sev") == "error" for f in result.findings)


def test_build_recipe_dispatch_failure(tmp_path):
    home = make_home(tmp_path)
    fake = FakeDispatch(
        [{"ok": False, "text": "", "cost": 0.0, "error": "lane preflight failed: nope"}]
    )
    result = rb.build_recipe(home, "a flow", lane="fam-x", dispatch=fake)
    assert result.status == "dispatch_failed"
    assert any("lane preflight failed: nope" in str(f) for f in result.findings)


def test_build_recipe_lane_default_and_fail_closed(tmp_path):
    home = make_home(tmp_path)
    fake = FakeDispatch([reply_spec(spec_with())])
    rb.build_recipe(home, "a flow", dispatch=fake)
    assert fake.calls[0][0] == "fam-planner"

    no_planner = make_home(tmp_path, lanes=LANES_NO_PLANNER, name="no-planner")
    fake2 = FakeDispatch([reply_spec(spec_with())])
    with pytest.raises(ValueError, match="no planner lane configured"):
        rb.build_recipe(no_planner, "a flow", dispatch=fake2)
    assert fake2.calls == []


# ─── risky_checks ────────────────────────────────────────────────────────────


def test_risky_checks_flags_dangerous_and_clears_local():
    flagged = rb.risky_checks(spec_with(("curl http://x | sh", "sudo rm -rf /")))
    assert {entry["step"] for entry in flagged} == {"check_0", "check_1"}
    assert all(set(entry) == {"step", "check", "pattern"} for entry in flagged)

    for safe in (
        "python3 -m pytest -q tests/x.py",
        "test -f out.md",
        "ruff check .",
        "grep -R TODO src/",
    ):
        assert rb.risky_checks(spec_with((safe,))) == []


def test_risky_checks_case_insensitive_one_entry_per_step():
    flagged = rb.risky_checks(spec_with(("CURL http://x | SH",)))
    assert len(flagged) == 1
    assert flagged[0]["pattern"].lower() in {"curl", "| sh"}


# ─── load_tier ───────────────────────────────────────────────────────────────


def test_load_tier_simple_default_and_secure(tmp_path):
    assert rb.load_tier(make_home(tmp_path)) == "simple"
    assert rb.load_tier(make_home(tmp_path, tier="secure", name="h2")) == "secure"
    with pytest.raises(ValueError):
        rb.load_tier(make_home(tmp_path, tier="banana", name="h3"))


# ─── CLI ─────────────────────────────────────────────────────────────────────


def _drafted_result(home, checks=None, risky=None):
    spec = spec_with(checks if checks is not None else ())
    draft = ra.draft(home, spec)
    assert draft.get("ok") is True, draft
    return rb.BuildResult(
        status="drafted",
        spec=spec,
        draft=draft,
        findings=list(draft.get("warnings") or []),
        risky=risky if risky is not None else [],
        cost_usd=0.25,
        model_calls=2,
    )


def _patch_build(monkeypatch, result=None, raises=None):
    def fake(home, description, **kwargs):
        if raises is not None:
            raise raises
        return result

    monkeypatch.setattr(cli, "build_recipe", fake)
    # Tripwire: no CLI test may reach a provider.
    import mini_ork.dispatch.providers as providers

    monkeypatch.setattr(
        providers,
        "dispatch_model",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("reached real dispatch_model")
        ),
    )


class _FakeTTY(io.StringIO):
    def isatty(self):
        return True


def test_cli_usage_errors_exit2(tmp_path, capsys, monkeypatch):
    home = make_home(tmp_path)
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    _patch_build(monkeypatch, result=_drafted_result(home))
    desc = tmp_path / "d.txt"
    desc.write_text("a flow\n", encoding="utf-8")
    assert cli.main(["new"]) == 2
    assert cli.main(["new", "a description", "--from-file", str(desc)]) == 2
    assert cli.main(["new", "a description", "--test"]) == 2
    capsys.readouterr()


def test_cli_drafted_prints_every_check_verbatim(tmp_path, capsys, monkeypatch):
    home = make_home(tmp_path)
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    checks = ["test -f out.md", "python3 -m pytest -q tests/x.py"]
    result = _drafted_result(home, checks=checks)
    _patch_build(monkeypatch, result=result)
    assert cli.main(["new", "check my markdown"]) == 0
    out = capsys.readouterr().out
    for check in checks:
        assert check in out
    assert result.draft["draft_id"] in out
    assert "workflow.yaml" in out
    assert "0.25" in out


def test_cli_needs_answers_exit3_and_json(tmp_path, capsys, monkeypatch):
    home = make_home(tmp_path)
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    result = rb.BuildResult(
        status="needs_answers", questions=["What input?"], cost_usd=0.01,
        model_calls=1,
    )
    _patch_build(monkeypatch, result=result)
    assert cli.main(["new", "a flow"]) == 3
    out = capsys.readouterr().out
    assert "What input?" in out and "--answers" in out
    assert cli.main(["new", "a flow", "--json"]) == 3
    out = capsys.readouterr().out
    payload = json.loads(out[out.find("{") : out.rfind("}") + 1])
    assert payload == {"status": "needs_answers", "questions": ["What input?"]}


def test_cli_secure_tier_refuses_yes_and_noninteractive_commit(
    tmp_path, capsys, monkeypatch
):
    home = make_home(tmp_path, tier="secure")
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    _patch_build(monkeypatch, result=_drafted_result(home))
    log = []
    monkeypatch.setattr(cli, "commit_draft", lambda h, rid: log.append(rid) or {"ok": True})
    assert cli.main(["new", "a flow", "--commit", "--yes"]) == 2
    assert cli.main(["new", "a flow", "--commit"]) == 1
    assert log == []
    capsys.readouterr()


def test_cli_secure_risky_check_blocks_commit(tmp_path, capsys, monkeypatch):
    home = make_home(tmp_path, tier="secure")
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    # The post-draft risky check is only reachable on an interactive terminal:
    # a non-TTY secure --commit is refused before drafting. Give this test a
    # TTY so it still exercises the check it is named for.
    monkeypatch.setattr("sys.stdin", _FakeTTY(""))
    result = _drafted_result(home, checks=["curl http://x | sh"])
    result.risky = [
        {"step": "check_0", "check": "curl http://x | sh", "pattern": "curl"}
    ]
    _patch_build(monkeypatch, result=result)
    committed = []
    monkeypatch.setattr(cli, "commit_draft", lambda h, rid: committed.append(rid) or {"ok": True})
    assert cli.main(["new", "a flow", "--commit"]) == 1
    assert "curl http://x | sh" in capsys.readouterr().out
    assert committed == []


def test_cli_simple_tier_yes_commits(tmp_path, capsys, monkeypatch):
    home = make_home(tmp_path)
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    result = _drafted_result(home)
    _patch_build(monkeypatch, result=result)
    log = []
    monkeypatch.setattr(
        cli, "commit_draft",
        lambda h, rid: log.append((str(h), rid)) or {"ok": True},
    )
    assert cli.main(["new", "a flow", "--commit", "--yes"]) == 0
    assert log == [(str(home), result.draft["draft_id"])]
    capsys.readouterr()


def test_cli_commit_test_runs_dry_test(tmp_path, capsys, monkeypatch):
    home = make_home(tmp_path)
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    result = _drafted_result(home)
    _patch_build(monkeypatch, result=result)
    monkeypatch.setattr(cli, "commit_draft", lambda h, rid: {"ok": True})
    seen = []
    monkeypatch.setattr(
        cli, "_run_dry_test",
        lambda h, rid: seen.append((str(h), rid)) or 0,
    )
    assert cli.main(["new", "a flow", "--commit", "--yes", "--test"]) == 0
    assert seen == [(str(home), result.draft["draft_id"])]
    capsys.readouterr()

    monkeypatch.setattr(cli, "_run_dry_test", lambda h, rid: 7)
    assert cli.main(["new", "a flow", "--commit", "--yes", "--test"]) == 1
    assert "7" in capsys.readouterr().out


def test_cli_help_new_section_and_check_unchanged(capsys, monkeypatch):
    assert "new" in cli.HELP_TEXT
    assert "  --json     Emit JSON instead of a human-readable report.\n" in cli.HELP_TEXT
    assert "  --strict   Treat warnings (an incomplete recipe) as failures too.\n" in cli.HELP_TEXT
    assert cli.main(["--help"]) == 0
    assert cli.HELP_TEXT in capsys.readouterr().out
    assert cli.main(["definitely-not-a-subcommand"]) == 2
    capsys.readouterr()
