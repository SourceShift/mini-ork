"""`mini-ork providers roles` / `providers use` — the role → lane map.

Hermetic: every test builds its own temporary home whose
``config/agents.yaml`` template names the three roles the map is about
(``implementer: sonnet``, ``worker: sonnet``, ``reviewer: opus``), points
``MINI_ORK_HOME`` at it, and calls ``providers.main([...])`` directly. The
lanes themselves come from the repository's committed ``config/providers.yaml``
(``codex``, ``sonnet``, ``opus``); nothing here touches the network, the
secret store, or the operator's real home.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
import yaml

from mini_ork.cli import providers

TEMPLATE = (
    "lanes:\n"
    "  implementer: sonnet\n"
    "  worker: sonnet\n"
    "  reviewer: opus\n"
)


def _scaffold_home(base: Path, name: str = "home") -> Path:
    home = base / name
    (home / "config").mkdir(parents=True)
    (home / "config" / "agents.yaml").write_text(TEMPLATE, encoding="utf-8")
    return home


def _overlay_path(home: Path) -> Path:
    return home / "config" / "agents.local.yaml"


def _read_yaml(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = _scaffold_home(tmp_path)
    monkeypatch.setenv("MINI_ORK_HOME", str(h))
    monkeypatch.delenv("MINI_ORK_AGENTS", raising=False)
    monkeypatch.delenv("MINI_ORK_PROVIDERS", raising=False)
    return h


def test_use_codex_writes_the_default_roles_and_keeps_unrelated_keys(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`use codex` writes implementer and worker = codex into
    agents.local.yaml and keeps an existing unrelated overlay key."""
    overlay = _overlay_path(home)
    overlay.write_text(
        "lanes:\n  researcher: glm\npreferences:\n  theme: dark\n",
        encoding="utf-8",
    )

    assert providers.main(["use", "codex"]) == 0
    capsys.readouterr()

    document = _read_yaml(overlay)
    lanes = document.get("lanes") or {}
    assert lanes.get("implementer") == "codex"
    assert lanes.get("worker") == "codex"
    # the roles and keys the operator already had are still there
    assert lanes.get("researcher") == "glm"
    assert document.get("preferences") == {"theme": "dark"}


def test_use_repeated_role_flags_set_only_the_named_roles(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`use opus --role planner --role spec_reviewer` sets only those two
    roles."""
    assert providers.main(["use", "opus", "--role", "planner", "--role", "spec_reviewer"]) == 0
    capsys.readouterr()

    lanes = _read_yaml(_overlay_path(home)).get("lanes") or {}
    assert set(lanes) == {"planner", "spec_reviewer"}
    assert lanes["planner"] == "opus"
    assert lanes["spec_reviewer"] == "opus"


def test_use_unknown_lane_exits_two_and_writes_nothing(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unknown lane exits 2 and the overlay file is neither created nor
    changed."""
    overlay = _overlay_path(home)
    before = "lanes:\n  researcher: glm\n"
    overlay.write_text(before, encoding="utf-8")

    assert providers.main(["use", "no-such-lane"]) == 2
    captured = capsys.readouterr()
    assert "unknown lane" in captured.err
    assert "'no-such-lane'" in captured.err
    assert overlay.read_text(encoding="utf-8") == before

    # a failed lookup on a fresh home must not create the overlay either
    overlay.unlink()
    assert providers.main(["use", "no-such-lane"]) == 2
    capsys.readouterr()
    assert not overlay.exists()


def test_use_writes_the_mini_ork_agents_file_and_leaves_the_home_overlay_absent(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str]
) -> None:
    """With MINI_ORK_AGENTS pointing at an existing file, `use codex` writes
    that file and leaves <home>/config/agents.local.yaml absent."""
    env_file = tmp_path / "env-agents.yaml"
    env_file.write_text("", encoding="utf-8")
    monkeypatch.setenv("MINI_ORK_AGENTS", str(env_file))

    assert providers.main(["use", "codex", "--json"]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["lane"] == "codex"
    assert sorted(payload["roles"]) == ["implementer", "worker"]
    assert os.path.realpath(payload["path"]) == os.path.realpath(str(env_file))

    lanes = _read_yaml(env_file).get("lanes") or {}
    assert lanes.get("implementer") == "codex"
    assert lanes.get("worker") == "codex"
    assert not _overlay_path(home).exists()


def test_use_fails_closed_when_mini_ork_agents_names_a_missing_file(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str]
) -> None:
    """`$MINI_ORK_AGENTS` must already exist — a typo must not be created and
    must not fall back to the home overlay."""
    missing = tmp_path / "never-created.yaml"
    monkeypatch.setenv("MINI_ORK_AGENTS", str(missing))

    assert providers.main(["use", "codex"]) == 2
    captured = capsys.readouterr()
    assert captured.err.strip()
    assert not missing.exists()
    assert not _overlay_path(home).exists()


def test_roles_json_after_use_reports_the_merged_map_and_the_overlay_path(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`roles --json` after `use codex` reports implementer: codex,
    reviewer: opus, and the overlay path."""
    assert providers.main(["use", "codex"]) == 0
    capsys.readouterr()

    assert providers.main(["roles", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["lanes"] == {
        "implementer": "codex",
        "worker": "codex",
        "reviewer": "opus",
    }
    assert os.path.realpath(payload["overlay"]) == os.path.realpath(str(_overlay_path(home)))


def test_same_family_reviewer_is_reported_without_failing(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`use sonnet --json` reports same_family_reviewer: true and prints the
    note; `use codex --json` reports false and prints no note."""
    assert providers.main(["use", "sonnet", "--json"]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["same_family_reviewer"] is True
    assert (
        "note: reviewer opus is in the same model family (anthropic) as sonnet"
        in captured.err
    )

    assert providers.main(["use", "codex", "--json"]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["same_family_reviewer"] is False
    assert "note:" not in captured.err


def test_the_template_agents_yaml_is_byte_identical_after_every_use(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The template config/agents.yaml is byte-identical after every `use`."""
    template = home / "config" / "agents.yaml"
    before = template.read_bytes()

    for argv in (
        ["use", "codex"],
        ["use", "sonnet", "--role", "reviewer"],
        ["use", "opus", "--role", "planner", "--role", "spec_reviewer"],
    ):
        assert providers.main(argv) == 0
        capsys.readouterr()

    assert template.read_bytes() == before
    assert _overlay_path(home).is_file()


def test_roles_text_prints_one_line_per_role_sorted(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`roles` prints one `<role>  <lane>` line per role, sorted by role."""
    assert providers.main(["use", "codex"]) == 0
    capsys.readouterr()

    assert providers.main(["roles"]) == 0
    out = capsys.readouterr().out
    assert [line for line in out.splitlines() if line.strip()] == [
        "implementer  codex",
        "reviewer  opus",
        "worker  codex",
    ]


def test_roles_reports_no_overlay_before_the_first_use(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`roles --json` before any `use` reports the template's lanes and a
    null overlay."""
    assert providers.main(["roles", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["lanes"] == {
        "implementer": "sonnet",
        "worker": "sonnet",
        "reviewer": "opus",
    }
    assert payload["overlay"] is None


def test_roles_exits_two_on_a_malformed_overlay(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A malformed overlay is exit 2 with the loader's message on stderr."""
    _overlay_path(home).write_text("lanes: {\n", encoding="utf-8")

    assert providers.main(["roles"]) == 2
    captured = capsys.readouterr()
    assert "malformed personal agents overlay" in captured.err


def test_home_flag_wins_over_mini_ork_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Both verbs accept --home, and it wins over MINI_ORK_HOME."""
    flagged = _scaffold_home(tmp_path, name="flagged-home")
    decoy = tmp_path / "decoy-home"
    decoy.mkdir()
    monkeypatch.setenv("MINI_ORK_HOME", str(decoy))
    monkeypatch.delenv("MINI_ORK_AGENTS", raising=False)

    assert providers.main(["use", "codex", "--home", str(flagged)]) == 0
    capsys.readouterr()
    assert _overlay_path(flagged).is_file()
    assert not _overlay_path(decoy).exists()

    assert providers.main(["roles", "--home", str(flagged), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["lanes"]["implementer"] == "codex"
    assert payload["lanes"]["reviewer"] == "opus"


def test_use_creates_the_missing_parent_directory_of_the_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The home overlay is created, with its parent directory, when missing."""
    late_home = tmp_path / "late-home"
    late_home.mkdir()
    monkeypatch.delenv("MINI_ORK_AGENTS", raising=False)

    assert providers.main(["use", "codex", "--home", str(late_home)]) == 0
    capsys.readouterr()

    overlay = late_home / "config" / "agents.local.yaml"
    assert overlay.is_file()
    lanes = _read_yaml(overlay).get("lanes") or {}
    assert lanes.get("implementer") == "codex"
    assert lanes.get("worker") == "codex"


def test_a_new_overlay_is_0644_and_an_existing_one_keeps_its_mode(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A new file is mode 0644; an existing file keeps its mode."""
    overlay = _overlay_path(home)

    assert providers.main(["use", "codex"]) == 0
    capsys.readouterr()
    assert stat.S_IMODE(overlay.stat().st_mode) == 0o644

    os.chmod(overlay, 0o600)
    assert providers.main(["use", "sonnet", "--role", "implementer"]) == 0
    capsys.readouterr()
    assert stat.S_IMODE(overlay.stat().st_mode) == 0o600


def test_use_text_output_names_the_roles_the_lane_and_the_overlay(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Text output: `<roles joined by ", "> → <lane> (<overlay path>)`."""
    assert providers.main(["use", "codex"]) == 0
    out = capsys.readouterr().out.strip()
    assert "implementer, worker → codex" in out
    printed = out.rsplit("(", 1)[1].rsplit(")", 1)[0]
    assert os.path.realpath(printed) == os.path.realpath(str(_overlay_path(home)))


def test_usage_lists_the_roles_and_use_verbs(capsys: pytest.CaptureFixture[str]) -> None:
    """Both verbs are listed in the usage text."""
    assert providers.main(["--help"]) == 0
    out = capsys.readouterr().out
    assert "providers roles" in out
    assert "providers use" in out
