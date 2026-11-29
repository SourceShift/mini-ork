"""The typed optional-credential signal: ``ProviderSecretMissing``.

``resolve_provider_secret`` raises ``ProviderSecretMissing`` (a subclass of
``ProviderUnavailableError``) only for the final "no value anywhere" case. A
broken vault keeps raising plain ``ProviderUnavailableError``, so optional
credential readers can tell "absent, fine to skip" from "vault is unusable,
fail closed" by type — never by matching the message text.
"""
from __future__ import annotations

import pytest

from mini_ork.remote.providers import base

ABSENT_KEY = "MO_TEST_PROVIDER_KEY"


@pytest.fixture
def isolated_vault(monkeypatch, tmp_path):
    """Point the vault's file backend at an empty tmp home — never the real store."""
    monkeypatch.setenv("MINI_ORK_HOME", str(tmp_path))
    monkeypatch.setenv("MINI_ORK_SECRETS", str(tmp_path / "config" / "secrets.local.sh"))
    monkeypatch.delenv(ABSENT_KEY, raising=False)
    return tmp_path


def test_provider_secret_missing_is_a_provider_unavailable_error():
    assert issubclass(base.ProviderSecretMissing, base.ProviderUnavailableError)
    assert "ProviderSecretMissing" in base.__all__


def test_absent_key_raises_provider_secret_missing(isolated_vault):
    env = {"MINI_ORK_HOME": str(isolated_vault)}
    with pytest.raises(base.ProviderSecretMissing) as excinfo:
        base.resolve_provider_secret(ABSENT_KEY, env, provider="fake")
    # The exact current message still names the key; only the class changed.
    assert f"needs {ABSENT_KEY}" in str(excinfo.value)


def test_broken_vault_keeps_raising_plain_unavailable(tmp_path, monkeypatch):
    home = tmp_path / "broken-vault-home"
    (home / "config").mkdir(parents=True)
    (home / "config" / "vault.yaml").write_text(
        "backends:\n"
        "  - type: command\n"
        '    argv: [mo-no-such-command, "{key}"]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.delenv(ABSENT_KEY, raising=False)
    env = {"MINI_ORK_HOME": str(home)}
    with pytest.raises(base.ProviderUnavailableError) as excinfo:
        base.resolve_provider_secret(ABSENT_KEY, env, provider="fake")
    assert not isinstance(excinfo.value, base.ProviderSecretMissing), (
        "a broken vault is a setup error, not the not-configured-anywhere signal")
    assert "unusable" in str(excinfo.value)
