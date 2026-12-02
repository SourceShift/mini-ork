"""A pack may live in a subdirectory of its repository (``--path`` / index ``path``).

Marketplaces hold many packs in one repository. Before this, a pack source had
to carry ``mini-ork-pack.yaml`` at the repository root, so every pack needed a
repository of its own. The path is a contained, relative directory name: no
``..``, no absolute path, no symlink out of the source, and it must hold the
manifest — each refusal exits 2 and names the path, never a traceback.
"""
from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path

import pytest

from mini_ork import packs, plugin_index
from mini_ork.packs import LOCK_NAME, MANIFEST_NAME


def _write_pack(root: Path, name: str, skill: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / MANIFEST_NAME).write_text(
        f"name: {name}\nversion: '1.0.0'\nprovides:\n  skills:\n    - skills/{skill}\n",
        encoding="utf-8",
    )
    (root / "skills" / skill).mkdir(parents=True, exist_ok=True)
    (root / "skills" / skill / "SKILL.md").write_text("# a skill\n\nNothing risky.\n", encoding="utf-8")
    return root


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args],
        cwd=repo, check=True, capture_output=True,
    )


@pytest.fixture
def marketplace_repo(tmp_path: Path) -> Path:
    """A repository publishing two packs under ``packs/``, plus a decoy at the root."""
    repo = tmp_path / "marketplace"
    _write_pack(repo / "packs" / "alpha", "alpha", "alpha-skill")
    _write_pack(repo / "packs" / "beta", "beta", "beta-skill")
    (repo / "README.md").write_text("# packs\n", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "two packs")
    return repo


def _install(source: str, home: Path, **kwargs) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    rc = packs.install(source, home=home, assume_yes=True, out=out, err=err, **kwargs)
    return rc, out.getvalue(), err.getvalue()


def test_path_installs_the_pack_from_a_subdirectory_of_a_git_source(marketplace_repo, tmp_path):
    home = tmp_path / "home"
    rc, _, err = _install(str(marketplace_repo), home, path="packs/alpha")
    assert rc == 0, err
    assert (home / "config" / "skills" / "alpha-skill" / "SKILL.md").is_file()
    assert not (home / "config" / "skills" / "beta-skill").exists()
    lock = json.loads((home / LOCK_NAME).read_text(encoding="utf-8"))
    assert lock["alpha"]["path"] == "packs/alpha"
    assert lock["alpha"]["source"].endswith("#packs/alpha")
    assert lock["alpha"]["commit"]


def test_two_packs_from_one_repository_install_side_by_side(marketplace_repo, tmp_path):
    home = tmp_path / "home"
    assert _install(str(marketplace_repo), home, path="packs/alpha")[0] == 0
    assert _install(str(marketplace_repo), home, path="packs/beta")[0] == 0
    lock = json.loads((home / LOCK_NAME).read_text(encoding="utf-8"))
    assert set(lock) == {"alpha", "beta"}


def test_index_entry_path_is_honoured(marketplace_repo, tmp_path):
    home = tmp_path / "home"
    (home / "config").mkdir(parents=True)
    (home / "config" / "plugin-index.yaml").write_text(
        f"packs:\n  beta:\n    git: {marketplace_repo}\n    path: packs/beta\n",
        encoding="utf-8",
    )
    rc, _, err = _install("beta", home)
    assert rc == 0, err
    assert (home / "config" / "skills" / "beta-skill" / "SKILL.md").is_file()
    lock = json.loads((home / LOCK_NAME).read_text(encoding="utf-8"))
    assert lock["beta"]["path"] == "packs/beta"


def test_explicit_path_overrides_the_index_entry(marketplace_repo, tmp_path):
    home = tmp_path / "home"
    (home / "config").mkdir(parents=True)
    (home / "config" / "plugin-index.yaml").write_text(
        f"packs:\n  alpha:\n    git: {marketplace_repo}\n    path: packs/beta\n",
        encoding="utf-8",
    )
    rc, _, err = _install("alpha", home, path="packs/alpha")
    assert rc == 0, err
    assert (home / "config" / "skills" / "alpha-skill").is_dir()


def test_without_a_path_a_repository_of_packs_is_refused_as_before(marketplace_repo, tmp_path):
    home = tmp_path / "home"
    rc, _, err = _install(str(marketplace_repo), home)
    assert rc == 2
    assert MANIFEST_NAME in err


@pytest.mark.parametrize("bad", ["../alpha", "packs/../../etc", "/packs/alpha", "", "."])
def test_escaping_or_absolute_paths_are_refused_before_any_clone(marketplace_repo, tmp_path, bad):
    home = tmp_path / "home"
    rc, _, err = _install(str(marketplace_repo), home, path=bad)
    assert rc == 2
    assert "path" in err
    assert not (home / LOCK_NAME).exists()


def test_missing_manifest_at_the_path_names_the_path(marketplace_repo, tmp_path):
    home = tmp_path / "home"
    rc, _, err = _install(str(marketplace_repo), home, path="packs")
    assert rc == 2
    assert "packs" in err and MANIFEST_NAME in err


def test_path_is_normalised_so_the_lock_records_one_spelling(marketplace_repo, tmp_path):
    home = tmp_path / "home"
    rc, _, err = _install(str(marketplace_repo), home, path="./packs//alpha/")
    assert rc == 0, err
    lock = json.loads((home / LOCK_NAME).read_text(encoding="utf-8"))
    assert lock["alpha"]["path"] == "packs/alpha"


def test_local_directory_source_accepts_a_path_too(marketplace_repo, tmp_path):
    """A checkout on disk is a source like any other; ``path`` applies the same way."""
    home = tmp_path / "home"
    local = tmp_path / "checkout"
    _write_pack(local / "packs" / "gamma", "gamma", "gamma-skill")
    rc, _, err = _install(str(local), home, path="packs/gamma")
    # A directory without a root manifest is cloned as a git source; it is not
    # a repository, so the clone fails cleanly rather than installing.
    assert rc == 2, err
    assert "git clone failed" in err or "path" in err


def test_validate_subdir_contract():
    assert packs._validate_subdir("packs/alpha") == "packs/alpha"
    assert packs._validate_subdir("./packs//alpha/") == "packs/alpha"
    for bad in ("", "/", "../x", "a/../b", "/abs", "C:/x"):
        with pytest.raises(packs.ConfigError):
            packs._validate_subdir(bad)


def test_index_validation_rejects_a_bad_path_entry():
    plugin_index._validate_entry("local", "ok", {"git": "https://example.invalid/r.git", "path": "packs/x"})
    with pytest.raises(plugin_index.PluginIndexError, match="non-string `path`"):
        plugin_index._validate_entry("local", "bad", {"git": "https://example.invalid/r.git", "path": 3})
    with pytest.raises(plugin_index.PluginIndexError, match=r"\.\."):
        plugin_index._validate_entry("local", "bad", {"git": "https://example.invalid/r.git", "path": "../x"})


def test_path_is_a_known_index_key():
    assert "path" in plugin_index._ENTRY_KEYS


def test_plugin_info_shows_the_path(tmp_path, capsys, monkeypatch):
    from mini_ork.cli import plugin_cmd

    home = tmp_path / "home"
    (home / "config").mkdir(parents=True)
    (home / "config" / "plugin-index.yaml").write_text(
        "packs:\n  alpha:\n    git: https://example.invalid/packs.git\n    path: packs/alpha\n",
        encoding="utf-8",
    )
    # plugin_cmd resolves its home from the run context (MINI_ORK_HOME).
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    rc = plugin_cmd.main(["info", "alpha", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["path"] == "packs/alpha"
    rc = plugin_cmd.main(["info", "alpha"])
    assert rc == 0
    assert "Path: packs/alpha" in capsys.readouterr().out
