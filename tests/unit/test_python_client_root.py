"""`MiniOrk` must name the runner it cannot find, not fail with a bare OSError.

The PyPI wheel ships the importable primitives only, so `MiniOrk()` outside a
checkout resolves `root` to `site-packages`. That is a supported state for the
constructor — the failure has to happen where the launcher is actually needed,
with a message that says how to fix it. These tests pin the three ways `root`
is chosen and the fail-closed branch.
"""

from __future__ import annotations

import sys

import pytest

from mini_ork.client import MiniOrk, MiniOrkError


def _skeleton(root):
    """A checkout-shaped tree: the launcher is all `_cli_command` inspects."""
    launcher = root / "bin" / "mini-ork"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    return launcher


def test_explicit_root_wins(tmp_path, monkeypatch):
    launcher = _skeleton(tmp_path)
    monkeypatch.setenv("MINI_ORK_ROOT", str(tmp_path / "from-env"))

    client = MiniOrk(root=tmp_path)

    assert client.root == tmp_path.resolve()
    assert client._cli_command("run", "x.md") == [sys.executable, str(launcher), "run", "x.md"]


def test_mini_ork_root_env_is_honoured(tmp_path, monkeypatch):
    launcher = _skeleton(tmp_path)
    monkeypatch.setenv("MINI_ORK_ROOT", str(tmp_path))

    assert MiniOrk()._cli_command("version") == [sys.executable, str(launcher), "version"]


def test_missing_launcher_fails_closed_with_a_usable_message(tmp_path, monkeypatch):
    # A PyPI install: `root` resolves into a site-packages-shaped directory
    # that has no `bin/mini-ork`.
    monkeypatch.delenv("MINI_ORK_ROOT", raising=False)

    client = MiniOrk(root=tmp_path)

    with pytest.raises(MiniOrkError) as excinfo:
        client._cli_command("run")

    message = str(excinfo.value)
    assert str(tmp_path / "bin" / "mini-ork") in message
    # The two documented ways out, named in the failure itself.
    assert "root=" in message
    assert "MINI_ORK_ROOT" in message


def test_construction_alone_does_not_require_a_checkout(tmp_path, monkeypatch):
    # `write_provider_policy` and the typed objects are usable from a wheel;
    # only the subprocess paths need the launcher.
    monkeypatch.delenv("MINI_ORK_ROOT", raising=False)

    assert MiniOrk(root=tmp_path).root == tmp_path.resolve()


def test_a_tilde_means_the_home_directory(tmp_path, monkeypatch):
    # docs/PYTHON-SDK.md shows root="~/src/mini-ork"; no shell expands it here.
    monkeypatch.setenv("HOME", str(tmp_path))
    launcher = _skeleton(tmp_path / "src" / "mini-ork")

    client = MiniOrk(root="~/src/mini-ork", home="~/proj/.mini-ork", db="~/state.db")

    assert client._cli_command("version") == [sys.executable, str(launcher), "version"]
    assert client.home == (tmp_path / "proj" / ".mini-ork").resolve()
    assert client.db == (tmp_path / "state.db").resolve()
