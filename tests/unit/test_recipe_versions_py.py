"""Tests for ``mini_ork.recipe_versions`` and its ``recipes`` CLI wiring.

The version history is derived from the draft/published/backup layout that
``mini_ork.recipe_author`` already writes:

* ``<home>/recipes/<id>/`` — current published tree
* ``<home>/recipe-backups/<id>-<UTC-ts>/`` — previous published trees
* ``<home>/recipe-drafts/<id>/`` — uncommitted trees (+ ``draft.json``)

Every test builds that layout with the real ``draft`` / ``commit_draft``
primitives in a tmp home, so the module is exercised against the same files a
real ``recipes new --commit`` produces.
"""

from __future__ import annotations

import hashlib
import io
import json
import sys
from pathlib import Path

import pytest

from mini_ork import recipe_author, recipe_versions
from mini_ork.cli import recipes as recipes_cli

ALPHA = "specver-alpha"
BETA = "specver-beta"
GAMMA = "specver-gamma"
DESC_V1 = "alpha body of the recipe"
DESC_V2 = "beta body of the recipe"


def _spec(recipe_id: str, description: str) -> dict:
    return {
        "id": recipe_id,
        "description": description,
        "keywords": ["demo"],
        "input": "A path to look at.",
        "steps": [
            {
                "id": "scanner",
                "type": "researcher",
                "role": "planner",
                "instructions": "Read the input and summarize it.",
            },
            {
                "id": "gate",
                "type": "verifier",
                "check": "true",
                "after": ["scanner"],
            },
        ],
        "publish": False,
        "rollback_on_failure": False,
    }


def _commit_once(home: Path, recipe_id: str, description: str) -> None:
    drafted = recipe_author.draft(home, _spec(recipe_id, description))
    assert drafted.get("ok") is True, drafted
    committed = recipe_author.commit_draft(home, recipe_id)
    assert committed.get("ok") is True, committed


def _two_commits(home: Path, recipe_id: str = ALPHA) -> str:
    """Publish v1 then v2; return the single backup's version string."""
    _commit_once(home, recipe_id, DESC_V1)
    _commit_once(home, recipe_id, DESC_V2)
    versions = _backup_versions(home, recipe_id)
    assert len(versions) == 1, versions
    return versions[0]


def _backup_versions(home: Path, recipe_id: str = ALPHA) -> list[str]:
    root = home / "recipe-backups"
    if not root.is_dir():
        return []
    return sorted(
        entry.name[len(recipe_id) + 1:]
        for entry in root.iterdir()
        if entry.is_dir() and entry.name.startswith(recipe_id + "-")
    )


def _declared_tree_sha256(tree: Path) -> str:
    """Independent re-statement of the declared hash formula."""
    lines = []
    for path in tree.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(tree)
        if "__pycache__" in rel.parts:
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        lines.append(f"{rel.as_posix()}\0{digest}\n")
    lines.sort()
    return hashlib.sha256("".join(lines).encode("utf-8")).hexdigest()


# ─────────────────────────────────────────────────────────────────────────────
# list_versions / tree_sha256
# ─────────────────────────────────────────────────────────────────────────────


def test_list_versions_two_commits_newest_first(tmp_path):
    home = tmp_path / ".mini-ork"
    ts1 = _two_commits(home)

    versions = recipe_versions.list_versions(home, ALPHA)

    assert [entry["version"] for entry in versions] == ["current", ts1]
    assert versions[0]["path"] and versions[0]["created_at"]
    assert len(versions[0]["tree_sha256"]) == 64
    assert len(versions[1]["tree_sha256"]) == 64
    assert versions[0]["tree_sha256"] != versions[1]["tree_sha256"]


def test_tree_sha256_formula_and_pycache_skip(tmp_path):
    home = tmp_path / ".mini-ork"
    ts1 = _two_commits(home)
    published = home / "recipes" / ALPHA

    versions = recipe_versions.list_versions(home, ALPHA)
    assert versions[0]["tree_sha256"] == _declared_tree_sha256(published)
    assert versions[1]["tree_sha256"] == _declared_tree_sha256(
        home / "recipe-backups" / f"{ALPHA}-{ts1}"
    )

    pycache = published / "__pycache__"
    pycache.mkdir()
    (pycache / "noise.pyc").write_bytes(b"\x00pyc")
    assert (
        recipe_versions.list_versions(home, ALPHA)[0]["tree_sha256"]
        == versions[0]["tree_sha256"]
    )

    spec_json = published / "recipe.spec.json"
    spec_json.write_text(
        spec_json.read_text(encoding="utf-8").replace(
            DESC_V2, DESC_V2 + " touched"
        ),
        encoding="utf-8",
    )
    assert (
        recipe_versions.list_versions(home, ALPHA)[0]["tree_sha256"]
        != versions[0]["tree_sha256"]
    )


def test_unknown_id_raises_value_error(tmp_path):
    home = tmp_path / ".mini-ork"
    _two_commits(home)
    with pytest.raises(ValueError):
        recipe_versions.list_versions(home, "never-written")


@pytest.mark.parametrize("bad_id", ["../x", "a/b", "..", ""])
def test_unsafe_ids_raise_value_error(tmp_path, bad_id):
    home = tmp_path / ".mini-ork"
    _two_commits(home)
    with pytest.raises(ValueError):
        recipe_versions.list_versions(home, bad_id)
    with pytest.raises(ValueError):
        recipe_versions.validate_recipe_id(bad_id)


# ─────────────────────────────────────────────────────────────────────────────
# diff_versions
# ─────────────────────────────────────────────────────────────────────────────


def test_diff_shows_changed_line(tmp_path):
    home = tmp_path / ".mini-ork"
    ts1 = _two_commits(home)

    out = recipe_versions.diff_versions(home, ALPHA, ts1)

    lines = out.splitlines()
    assert any(line.startswith("-") and DESC_V1 in line for line in lines), out
    assert any(line.startswith("+") and DESC_V2 in line for line in lines), out
    assert any(line.startswith("---") for line in lines), out
    assert any(line.startswith("+++") for line in lines), out
    assert f"a/{ts1}" in out


def test_diff_identical_versions_is_empty(tmp_path):
    home = tmp_path / ".mini-ork"
    ts1 = _two_commits(home)
    assert recipe_versions.diff_versions(home, ALPHA, ts1, ts1) == ""
    assert recipe_versions.diff_versions(home, ALPHA, "current") == ""


def test_diff_binary_reports_binary_differs(tmp_path):
    home = tmp_path / ".mini-ork"
    _commit_once(home, ALPHA, DESC_V1)
    published = home / "recipes" / ALPHA
    (published / "blob.bin").write_bytes(b"\x00\xff\xfe" + b"A" * 10)
    _commit_once(home, ALPHA, DESC_V2)
    (published / "blob.bin").write_bytes(b"\x00\xff\xfe" + b"B" * 10)
    ts1 = _backup_versions(home)[0]

    assert "binary differs" in recipe_versions.diff_versions(home, ALPHA, ts1)


# ─────────────────────────────────────────────────────────────────────────────
# rollback
# ─────────────────────────────────────────────────────────────────────────────


def test_rollback_restores_previous_and_audits(tmp_path):
    home = tmp_path / ".mini-ork"
    ts1 = _two_commits(home)
    before = recipe_versions.list_versions(home, ALPHA)
    hash_v2, hash_v1 = before[0]["tree_sha256"], before[1]["tree_sha256"]

    result = recipe_versions.rollback(home, ALPHA)

    assert result.get("ok") is True, result
    assert result["recipe"] == ALPHA
    assert result["restored"] == ts1
    new_backup = result["backup_of_previous"]
    assert new_backup not in ("", "current", ts1)

    after = recipe_versions.list_versions(home, ALPHA)
    assert [entry["version"] for entry in after] == [
        "current", new_backup, ts1,
    ]
    assert after[0]["tree_sha256"] == hash_v1
    assert after[1]["tree_sha256"] == hash_v2
    assert (home / "recipe-backups" / f"{ALPHA}-{new_backup}").is_dir()

    audit = home / "audit" / "recipe-versions.jsonl"
    assert audit.is_file()
    assert (audit.stat().st_mode & 0o777) == 0o600
    entries = [
        json.loads(line)
        for line in audit.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    last = entries[-1]
    for key in ("at", "recipe", "restored", "backup_of_previous", "ok"):
        assert key in last, last
    assert last["restored"] == ts1
    assert last["backup_of_previous"] == new_backup
    assert last["ok"] is True


def test_rollback_failed_check_restores_current(tmp_path):
    home = tmp_path / ".mini-ork"
    ts1 = _two_commits(home)
    hash_current = recipe_versions.list_versions(home, ALPHA)[0]["tree_sha256"]
    (home / "recipe-backups" / f"{ALPHA}-{ts1}" / "workflow.yaml").write_text(
        "{invalid yaml [", encoding="utf-8"
    )

    result = recipe_versions.rollback(home, ALPHA)

    assert result.get("ok") is False, result
    assert result.get("findings"), result
    assert (
        recipe_versions.list_versions(home, ALPHA)[0]["tree_sha256"]
        == hash_current
    )
    assert _backup_versions(home) == [ts1], "failed rollback must not add a backup"


def test_rollback_to_current_is_noop(tmp_path):
    home = tmp_path / ".mini-ork"
    ts1 = _two_commits(home)
    hash_current = recipe_versions.list_versions(home, ALPHA)[0]["tree_sha256"]

    result = recipe_versions.rollback(home, ALPHA, to="current")

    assert result.get("ok") is False, result
    assert (
        recipe_versions.list_versions(home, ALPHA)[0]["tree_sha256"]
        == hash_current
    )
    assert _backup_versions(home) == [ts1]


def test_rollback_unknown_version(tmp_path):
    home = tmp_path / ".mini-ork"
    _two_commits(home)
    result = recipe_versions.rollback(home, ALPHA, to="20990101T000000Z")
    assert result.get("ok") is False, result


def test_backups_of_longer_id_are_not_versions_of_prefix(tmp_path):
    """F1: ``<id>-`` alone would hand ``x`` the backups of ``x-<name>``."""
    home = tmp_path / ".mini-ork"
    alpha_ts = _two_commits(home)
    longer = ALPHA + "-zulu"
    _two_commits(home, longer)

    versions = recipe_versions.list_versions(home, ALPHA)
    assert [entry["version"] for entry in versions] == ["current", alpha_ts]

    # Rolling back with no --to must restore alpha's own backup, never zulu's
    # tree (whose ``zulu-<ts>`` suffix used to sort above alpha's timestamp).
    result = recipe_versions.rollback(home, ALPHA)
    assert result.get("ok") is True, result
    assert result["restored"] == alpha_ts
    assert (home / "recipes" / longer / "workflow.yaml").is_file()


def test_rollback_version_cannot_escape_the_recipe_tree(tmp_path):
    """F3: a ``--to`` value with ``..``/separators is refused before any join."""
    home = tmp_path / ".mini-ork"
    ts1 = _two_commits(home)
    _two_commits(home, "specver-zulu")
    hash_current = recipe_versions.list_versions(home, ALPHA)[0]["tree_sha256"]

    escaped = f"{ts1}/../../recipes/specver-zulu"
    with pytest.raises(recipe_versions.UnknownVersion):
        recipe_versions.rollback(home, ALPHA, to=escaped)
    with pytest.raises(recipe_versions.UnknownVersion):
        recipe_versions.diff_versions(home, ALPHA, escaped)

    assert (
        recipe_versions.list_versions(home, ALPHA)[0]["tree_sha256"]
        == hash_current
    )
    assert _backup_versions(home) == [ts1]


def test_rollback_unwritable_audit_undoes_the_swap(tmp_path):
    """F2: a rollback that cannot be recorded must not stay published."""
    home = tmp_path / ".mini-ork"
    ts1 = _two_commits(home)
    hash_current = recipe_versions.list_versions(home, ALPHA)[0]["tree_sha256"]
    # ``audit`` as a file makes the audit dir mkdir fail deterministically.
    (home / "audit").write_text("not a dir\n", encoding="utf-8")

    result = recipe_versions.rollback(home, ALPHA)

    assert result.get("ok") is False, result
    assert (
        recipe_versions.list_versions(home, ALPHA)[0]["tree_sha256"]
        == hash_current
    ), "audit failure must leave the published tree unchanged"
    assert _backup_versions(home) == [ts1], "an undone rollback adds no backup"


def test_rollback_check_raising_leaves_current_unchanged(tmp_path, monkeypatch):
    """F2: the check runs on a staged copy, so a raise leaves current intact."""
    home = tmp_path / ".mini-ork"
    ts1 = _two_commits(home)
    hash_current = recipe_versions.list_versions(home, ALPHA)[0]["tree_sha256"]

    def boom(_home, _recipe_id):
        raise RuntimeError("check exploded")

    monkeypatch.setattr(recipe_versions, "_check_findings", boom)

    result = recipe_versions.rollback(home, ALPHA)

    assert result.get("ok") is False, result
    assert "check exploded" in result["error"]
    assert (
        recipe_versions.list_versions(home, ALPHA)[0]["tree_sha256"]
        == hash_current
    )
    assert _backup_versions(home) == [ts1]


# ─────────────────────────────────────────────────────────────────────────────
# draft_status
# ─────────────────────────────────────────────────────────────────────────────


def test_draft_status_new_changed_same(tmp_path):
    home = tmp_path / ".mini-ork"
    _commit_once(home, ALPHA, DESC_V1)
    assert recipe_author.draft(home, _spec(ALPHA, DESC_V1)).get("ok") is True
    _commit_once(home, BETA, DESC_V1)
    assert recipe_author.draft(home, _spec(BETA, DESC_V2)).get("ok") is True
    assert recipe_author.draft(home, _spec(GAMMA, DESC_V1)).get("ok") is True

    rows = {row["recipe"]: row for row in recipe_versions.draft_status(home)}

    assert set(rows) == {ALPHA, BETA, GAMMA}
    assert rows[ALPHA]["state"] == "same"
    assert rows[BETA]["state"] == "changed"
    assert rows[GAMMA]["state"] == "new"
    assert rows[GAMMA]["published_tree_sha256"] is None
    assert rows[ALPHA]["published_tree_sha256"] == rows[ALPHA]["draft_tree_sha256"]
    for row in rows.values():
        assert row["draft_tree_sha256"]


def test_draft_status_empty_home(tmp_path):
    assert recipe_versions.draft_status(tmp_path / ".mini-ork") == []


# ─────────────────────────────────────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────────────────────────────────────


def _cli_home(tmp_path: Path, monkeypatch) -> Path:
    home = tmp_path / ".mini-ork"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.setenv("MINI_ORK_ROOT", str(home))
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    return home


def _write_secure_tier(home: Path) -> None:
    (home / "config").mkdir(parents=True, exist_ok=True)
    (home / "config" / "recipe-builder.yaml").write_text(
        "tier: secure\n", encoding="utf-8"
    )


def test_cli_versions_json(tmp_path, monkeypatch, capsys):
    home = _cli_home(tmp_path, monkeypatch)
    ts1 = _two_commits(home)

    assert recipes_cli.main(["versions", ALPHA, "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["versions"][0]["version"] == "current"
    assert ts1 in json.dumps(payload)


def test_cli_rollback_yes_simple_tier_exits_0(tmp_path, monkeypatch):
    home = _cli_home(tmp_path, monkeypatch)
    _two_commits(home)
    assert recipes_cli.main(["rollback", ALPHA, "--yes"]) == 0


def test_cli_rollback_yes_secure_tier_refused_before_work(tmp_path, monkeypatch):
    home = _cli_home(tmp_path, monkeypatch)
    _two_commits(home)
    _write_secure_tier(home)
    hash_before = recipe_versions.list_versions(home, ALPHA)[0]["tree_sha256"]
    backups_before = _backup_versions(home)

    assert recipes_cli.main(["rollback", ALPHA, "--yes"]) == 2

    assert (
        recipe_versions.list_versions(home, ALPHA)[0]["tree_sha256"]
        == hash_before
    )
    assert _backup_versions(home) == backups_before


def test_cli_rollback_secure_non_tty_exits_1(tmp_path, monkeypatch):
    home = _cli_home(tmp_path, monkeypatch)
    _two_commits(home)
    _write_secure_tier(home)
    assert recipes_cli.main(["rollback", ALPHA]) == 1


@pytest.mark.parametrize(
    "argv",
    [
        ["versions", "../x"],
        ["versions", "a/b"],
        ["diff", "../x", "current"],
        ["rollback", "../x", "--yes"],
    ],
)
def test_cli_unsafe_id_exits_2(tmp_path, monkeypatch, argv):
    _cli_home(tmp_path, monkeypatch)
    _two_commits(tmp_path / ".mini-ork")
    assert recipes_cli.main(argv) == 2


def test_cli_rollback_unknown_version_exits_1(tmp_path, monkeypatch):
    _cli_home(tmp_path, monkeypatch)
    _two_commits(tmp_path / ".mini-ork")
    rc = recipes_cli.main(
        ["rollback", ALPHA, "--yes", "--to", "20990101T000000Z"]
    )
    assert rc == 1


def test_cli_diff_shows_change(tmp_path, monkeypatch, capsys):
    home = _cli_home(tmp_path, monkeypatch)
    ts1 = _two_commits(home)

    assert recipes_cli.main(["diff", ALPHA, ts1]) == 0

    out = capsys.readouterr().out
    assert DESC_V1 in out and DESC_V2 in out


def test_cli_drafts_json(tmp_path, monkeypatch, capsys):
    home = _cli_home(tmp_path, monkeypatch)
    _two_commits(home)
    assert recipe_author.draft(home, _spec(GAMMA, DESC_V1)).get("ok") is True

    assert recipes_cli.main(["drafts", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert GAMMA in json.dumps(payload)


def test_help_text_lists_new_subcommands():
    for word in ("versions", "diff", "rollback", "drafts"):
        assert word in recipes_cli.HELP_TEXT, word
