"""Unit tests for the scoped API key store and its CLI.

Covers every Done When clause of the scoped-API-keys kickoff. The vault seam is
monkeypatched (`apikeys._vault_env`), never the vault module, so no test needs a
real secret store, network or operator home.
"""
from __future__ import annotations

import dataclasses
import json
import os
import re
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import mini_ork
import mini_ork.apikeys as apikeys
import mini_ork.cli.apikeys_cmd as apikeys_cmd
import mini_ork.cli.main as cli_main

REPO_ROOT = Path(mini_ork.__file__).resolve().parents[1]
TOKEN_RE = re.compile(r"^mok_[0-9a-f]{12}_[A-Za-z0-9_-]{43}$")
DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
FAKE_PEPPER = "9f" * 32

RECORD_FIELDS = {
    "key_id",
    "label",
    "scopes",
    "created_at",
    "expires_at",
    "revoked_at",
    "status",
}
STORE_ENTRY_FIELDS = {
    "label",
    "scopes",
    "digest",
    "created_at",
    "expires_at",
    "revoked_at",
}


class FakeVaultEnv:
    def __init__(self, pepper=None, gap=None):
        self._pepper = pepper
        self._gap = gap

    def resolve(self, key):
        return self._pepper

    def protection_gap(self):
        return self._gap


def write_tier(home: Path, tier: str) -> None:
    (home / "config").mkdir(parents=True, exist_ok=True)
    (home / "config" / "apikeys.yaml").write_text(f"tier: {tier}\n")


def use_secure_tier(monkeypatch, home: Path, pepper=FAKE_PEPPER, gap=None) -> None:
    write_tier(home, "secure")
    monkeypatch.setattr(apikeys, "_vault_env", lambda: FakeVaultEnv(pepper, gap))


def secret_of(token: str) -> str:
    return token.split("_", 2)[2]


def files_under(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file())


def parse_iso(value: str) -> datetime:
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def make_key(home: Path, *, label="test-label", scopes=("recipe:code-fix",),
             expires_days=None, now=T0) -> tuple[str, dict]:
    return apikeys.create_key(
        home, label=label, scopes=list(scopes), expires_days=expires_days, now=now
    )


# ── public API surface ──────────────────────────────────────────────────────


def test_public_api_surface():
    for name in ("load_tier", "create_key", "list_keys", "revoke_key",
                 "verify_key", "bearer_token"):
        assert callable(getattr(apikeys, name, None)), f"{name} missing/not callable"
    assert issubclass(apikeys.ApiKeyConfigError, Exception)
    assert dataclasses.is_dataclass(apikeys.KeyCheck)


def test_keycheck_frozen_with_documented_fields(tmp_path):
    fields = [f.name for f in dataclasses.fields(apikeys.KeyCheck)]
    assert fields == ["ok", "key_id", "label", "scopes", "reason"]
    token, _ = make_key(tmp_path)
    check = apikeys.verify_key(tmp_path, token, "recipe:code-fix", now=T0)
    assert isinstance(check.scopes, tuple)
    with pytest.raises(dataclasses.FrozenInstanceError):
        check.ok = False  # type: ignore[misc]


# ── token format ────────────────────────────────────────────────────────────


def test_token_shape_and_key_id_match(tmp_path):
    token, rec = make_key(tmp_path)
    assert TOKEN_RE.match(token), token
    assert token.split("_", 2)[1] == rec["key_id"]


def test_create_returns_public_record_without_digest(tmp_path):
    token, rec = make_key(tmp_path, label="once", scopes=["recipe:code-fix"])
    assert RECORD_FIELDS <= set(rec)
    assert "digest" not in rec
    assert rec["status"] == "active" and rec["label"] == "once"
    listed = json.dumps(apikeys.list_keys(tmp_path, now=T0))
    assert token not in listed and secret_of(token) not in listed


# ── store on disk ───────────────────────────────────────────────────────────


def test_store_shape_version_and_mode(tmp_path):
    _, rec = make_key(tmp_path)
    store_path = tmp_path / "apikeys.json"
    assert store_path.is_file()
    assert mode_of(store_path) == 0o600
    data = json.loads(store_path.read_text())
    assert data["version"] == 1
    assert set(data["keys"]) == {rec["key_id"]}
    entry = data["keys"][rec["key_id"]]
    assert set(entry) == STORE_ENTRY_FIELDS
    assert DIGEST_RE.match(entry["digest"])
    assert entry["expires_at"] is None and entry["revoked_at"] is None


def test_pepper_is_32_hex_bytes_mode_600(tmp_path):
    make_key(tmp_path)
    pepper = tmp_path / "config" / "apikeys.pepper"
    assert pepper.is_file()
    assert mode_of(pepper) == 0o600
    assert len(bytes.fromhex(pepper.read_text().strip())) == 32


def test_secret_never_at_rest(tmp_path):
    token, _ = make_key(tmp_path)
    secret = secret_of(token).encode()
    for path in files_under(tmp_path):
        assert secret not in path.read_bytes(), f"secret leaked into {path}"
    assert mode_of(tmp_path / "apikeys.json") == 0o600
    assert mode_of(tmp_path / "config" / "apikeys.pepper") == 0o600


def test_create_leaves_only_documented_files(tmp_path):
    make_key(tmp_path)
    allowed = {"apikeys.json", "apikeys.json.lock", "apikeys.pepper"}
    stray = [p.name for p in files_under(tmp_path) if p.name not in allowed]
    assert not stray, stray


# ── verify_key ──────────────────────────────────────────────────────────────


def test_create_then_verify_roundtrip(tmp_path):
    token, rec = make_key(tmp_path, label="rt", scopes=["recipe:code-fix"])
    check = apikeys.verify_key(tmp_path, token, "recipe:code-fix", now=T0)
    assert check.ok is True and check.reason == "ok"
    assert check.key_id == rec["key_id"]
    assert check.label == "rt"
    assert check.scopes == ("recipe:code-fix",)
    assert apikeys.verify_key(tmp_path, token, now=T0).ok is True


def test_scope_denied_for_other_recipe(tmp_path):
    token, _ = make_key(tmp_path, scopes=["recipe:code-fix"])
    check = apikeys.verify_key(tmp_path, token, "recipe:docs", now=T0)
    assert check.ok is False and check.reason == "scope_denied"


def test_star_scope_accepted_in_simple_tier(tmp_path):
    token, _ = make_key(tmp_path, scopes=["*"])
    for scope in ("recipe:code-fix", "recipe:docs"):
        assert apikeys.verify_key(tmp_path, token, scope, now=T0).reason == "ok"


@pytest.mark.parametrize("bad", [
    None,
    "",
    "mok_x",
    "mok_zzzzzzzzzzzz_" + "a" * 43,
    "random-string",
    "mok_abcdefabcdef_shortsecret",
    "moak_abcdefabcdef_" + "a" * 43,
])
def test_malformed_tokens_never_raise(tmp_path, bad):
    make_key(tmp_path, scopes=["recipe:code-fix"])
    check = apikeys.verify_key(tmp_path, bad, "recipe:code-fix", now=T0)
    assert isinstance(check, apikeys.KeyCheck)
    assert check.ok is False and check.reason == "malformed"


def test_well_formed_but_unknown_key(tmp_path):
    make_key(tmp_path)
    check = apikeys.verify_key(tmp_path, "mok_ffffffffffff_" + "b" * 43, now=T0)
    assert check.reason == "unknown_key"


def test_wrong_secret_bad_secret(tmp_path):
    token, rec = make_key(tmp_path)
    forgery = f"mok_{rec['key_id']}_" + "c" * 43
    assert apikeys.verify_key(tmp_path, forgery, now=T0).reason == "bad_secret"


def test_pepper_rotation_gives_bad_secret(tmp_path, monkeypatch):
    token, _ = make_key(tmp_path)
    (tmp_path / "config" / "apikeys.pepper").write_text("11" * 32 + "\n")
    assert apikeys.verify_key(tmp_path, token, now=T0).reason == "bad_secret"

    home2 = tmp_path / "secure"
    use_secure_tier(monkeypatch, home2, pepper=FAKE_PEPPER)
    token2, _ = make_key(home2)
    use_secure_tier(monkeypatch, home2, pepper="22" * 32)
    assert apikeys.verify_key(home2, token2, now=T0).reason == "bad_secret"


def test_verify_without_pepper_is_no_keys_and_creates_nothing(tmp_path):
    check = apikeys.verify_key(tmp_path, "mok_ab12cd34ef56_" + "d" * 43, now=T0)
    assert check.ok is False and check.reason == "no_keys"
    assert files_under(tmp_path) == []


def test_revoked_verifies_revoked_and_unknown_revoke_false(tmp_path):
    token, rec = make_key(tmp_path)
    assert apikeys.revoke_key(tmp_path, rec["key_id"], now=T0) is True
    assert apikeys.verify_key(tmp_path, token, now=T0).reason == "revoked"
    assert apikeys.revoke_key(tmp_path, "0" * 12, now=T0) is False


def test_double_revoke_keeps_first_revoked_at(tmp_path):
    _, rec = make_key(tmp_path)
    assert apikeys.revoke_key(tmp_path, rec["key_id"], now=T0) is True
    first = json.loads((tmp_path / "apikeys.json").read_text())["keys"][rec["key_id"]]["revoked_at"]
    assert apikeys.revoke_key(tmp_path, rec["key_id"], now=T0 + timedelta(days=3)) is True
    kept = json.loads((tmp_path / "apikeys.json").read_text())["keys"][rec["key_id"]]["revoked_at"]
    assert kept == first


def test_expiry_expired_key_and_status(tmp_path):
    token, rec = make_key(tmp_path, expires_days=1)
    after = T0 + timedelta(days=2)
    assert apikeys.verify_key(tmp_path, token, now=after).reason == "expired"
    statuses = {r["key_id"]: r["status"] for r in apikeys.list_keys(tmp_path, now=after)}
    assert statuses[rec["key_id"]] == "expired"
    assert {r["key_id"]: r["status"] for r in apikeys.list_keys(tmp_path, now=T0)}[rec["key_id"]] == "active"


def test_revoked_wins_over_expired(tmp_path):
    token, _ = make_key(tmp_path, expires_days=1)
    apikeys.revoke_key(tmp_path, token.split("_")[1], now=T0)
    check = apikeys.verify_key(tmp_path, token, now=T0 + timedelta(days=30))
    assert check.reason == "revoked"


def test_list_shape_never_contains_digest(tmp_path):
    _, rec = make_key(tmp_path, label="list-label", expires_days=1)
    records = apikeys.list_keys(tmp_path, now=T0)
    assert len(records) == 1
    for record in records:
        assert RECORD_FIELDS <= set(record)
        assert "digest" not in record
    # Status is derived from the injected clock, not wall time.
    assert records[0]["status"] == "active"
    after = T0 + timedelta(days=2)
    assert apikeys.list_keys(tmp_path, now=after)[0]["status"] == "expired"
    apikeys.revoke_key(tmp_path, rec["key_id"], now=T0)
    assert apikeys.list_keys(tmp_path, now=T0)[0]["status"] == "revoked"


def test_unreadable_expiry_fails_closed(tmp_path):
    token, rec = make_key(tmp_path)
    store_path = tmp_path / "apikeys.json"
    data = json.loads(store_path.read_text())
    data["keys"][rec["key_id"]]["expires_at"] = "not-a-timestamp"
    store_path.write_text(json.dumps(data))
    assert apikeys.verify_key(tmp_path, token, now=T0).reason == "expired"
    statuses = {r["key_id"]: r["status"] for r in apikeys.list_keys(tmp_path, now=T0)}
    assert statuses[rec["key_id"]] == "expired"


# ── tiers and pepper policy ─────────────────────────────────────────────────


def test_load_tier_missing_secure_invalid(tmp_path):
    assert apikeys.load_tier(tmp_path) == "simple"
    write_tier(tmp_path, "secure")
    assert apikeys.load_tier(tmp_path) == "secure"
    write_tier(tmp_path, "bogus")
    with pytest.raises(apikeys.ApiKeyConfigError):
        apikeys.load_tier(tmp_path)


def test_secure_missing_pepper_raises_naming_the_var(tmp_path, monkeypatch):
    use_secure_tier(monkeypatch, tmp_path, pepper=None)
    with pytest.raises(apikeys.ApiKeyConfigError) as exc:
        make_key(tmp_path)
    msg = str(exc.value)
    assert "MO_APIKEY_PEPPER" in msg
    assert "mini-ork vault which MO_APIKEY_PEPPER" in msg
    with pytest.raises(apikeys.ApiKeyConfigError):
        apikeys.verify_key(tmp_path, "mok_ffffffffffff_" + "e" * 43, now=T0)


def test_secure_protection_gap_raises(tmp_path, monkeypatch):
    use_secure_tier(monkeypatch, tmp_path, pepper=FAKE_PEPPER, gap="env-only chain")
    with pytest.raises(apikeys.ApiKeyConfigError) as exc:
        make_key(tmp_path)
    msg = str(exc.value)
    assert any(word in msg for word in ("sops", "openbao", "command")), msg
    assert FAKE_PEPPER not in msg


def test_secure_vault_failure_becomes_config_error(tmp_path, monkeypatch):
    from mini_ork.dispatch.vault import VaultError

    write_tier(tmp_path, "secure")

    class FailingVault:
        def resolve(self, key):
            raise VaultError("sops backend: cannot run sops")

        def protection_gap(self):
            return None

    monkeypatch.setattr(apikeys, "_vault_env", lambda: FailingVault())
    with pytest.raises(apikeys.ApiKeyConfigError) as exc:
        make_key(tmp_path)
    msg = str(exc.value)
    assert "cannot run sops" not in msg  # the vault's own text never rides along
    assert "vault" in msg.lower()
    tier, ready, detail = apikeys.tier_status(tmp_path)
    assert (tier, ready) == ("secure", False)
    assert "cannot run sops" not in detail


def test_secure_vault_env_construction_failure_is_config_error(tmp_path, monkeypatch):
    from mini_ork.dispatch.secrets import SecretStoreError

    write_tier(tmp_path, "secure")

    def broken_env():
        raise SecretStoreError("vault config must be a mapping with a 'backends:' list")

    monkeypatch.setattr(apikeys, "_vault_env", broken_env)
    with pytest.raises(apikeys.ApiKeyConfigError) as exc:
        make_key(tmp_path)
    assert "backends" not in str(exc.value)
    with pytest.raises(apikeys.ApiKeyConfigError):
        apikeys.verify_key(tmp_path, "mok_ffffffffffff_" + "e" * 43, now=T0)


def test_secure_protection_probe_failure_is_config_error(tmp_path, monkeypatch):
    from mini_ork.dispatch.vault import VaultError

    write_tier(tmp_path, "secure")

    class ProbeFails:
        def resolve(self, key):
            return FAKE_PEPPER

        def protection_gap(self):
            raise VaultError("cannot read vault config")

    monkeypatch.setattr(apikeys, "_vault_env", lambda: ProbeFails())
    with pytest.raises(apikeys.ApiKeyConfigError) as exc:
        make_key(tmp_path)
    assert "cannot read vault config" not in str(exc.value)


def test_create_key_regenerates_on_key_id_collision(tmp_path, monkeypatch):
    first_token, first = make_key(tmp_path)
    real_token_hex = apikeys.secrets.token_hex
    calls = {"n": 0}

    def colliding_token_hex(n):
        calls["n"] += 1
        return first["key_id"] if calls["n"] == 1 else real_token_hex(n)

    monkeypatch.setattr(apikeys.secrets, "token_hex", colliding_token_hex)
    _, second = make_key(tmp_path)
    assert second["key_id"] != first["key_id"]
    assert len(apikeys.list_keys(tmp_path, now=T0)) == 2
    assert apikeys.verify_key(tmp_path, first_token, now=T0).ok is True


def test_secure_success_never_touches_pepper_file(tmp_path, monkeypatch):
    home = tmp_path / "secure"
    use_secure_tier(monkeypatch, home, pepper=FAKE_PEPPER)
    token, _ = make_key(home)
    assert apikeys.verify_key(home, token, "recipe:code-fix", now=T0).ok is True
    assert not (home / "config" / "apikeys.pepper").exists()
    assert (home / "apikeys.json").is_file()


def test_secure_tier_rejects_star_scope(tmp_path, monkeypatch):
    use_secure_tier(monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="must name recipes"):
        make_key(tmp_path, scopes=["*"])


def test_create_key_rejects_invalid_scope_forms(tmp_path):
    for scopes in ([], ["read"], ["recipe:"], ["recipe:UPPER"], ["recipe:-x"],
                   ["*x"], ["recipe:a b"], ["recipe:" + "a" * 65]):
        with pytest.raises(ValueError):
            apikeys.create_key(tmp_path, label="s", scopes=scopes, now=T0)


# ── expiry ──────────────────────────────────────────────────────────────────


def test_simple_tier_expiry_defaults_to_none(tmp_path):
    token, rec = make_key(tmp_path)
    assert rec["expires_at"] is None
    assert apikeys.verify_key(tmp_path, token, now=T0 + timedelta(days=3650)).reason == "ok"
    _, rec7 = make_key(tmp_path, expires_days=7)
    assert abs(parse_iso(rec7["expires_at"]) - (T0 + timedelta(days=7))).total_seconds() <= 1


def test_secure_tier_expiry_default_and_bounds(tmp_path, monkeypatch):
    use_secure_tier(monkeypatch, tmp_path)
    _, rec = make_key(tmp_path, expires_days=None)
    assert abs(parse_iso(rec["expires_at"]) - (T0 + timedelta(days=90))).total_seconds() <= 1
    _, rec365 = make_key(tmp_path, expires_days=365)
    assert abs(parse_iso(rec365["expires_at"]) - (T0 + timedelta(days=365))).total_seconds() <= 1
    for bad in (0, -1, 366):
        with pytest.raises(ValueError):
            make_key(tmp_path, expires_days=bad)


# ── bearer_token ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("header, expected", [
    ("Bearer mok_abc_def", "mok_abc_def"),
    ("bearer mok_abc_def", "mok_abc_def"),
    ("BEARER t", "t"),
    (None, None),
    ("", None),
    ("Basic mok_abc_def", None),
    ("Bearer", None),
    ("mok_abc_def", None),
])
def test_bearer_token_case_insensitive(header, expected):
    assert apikeys.bearer_token(header) == expected


# ── CLI ─────────────────────────────────────────────────────────────────────


def run_cli(capsys, monkeypatch, home: Path, argv: list[str]) -> tuple[int, str, str]:
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.setenv("MINI_ORK_ROOT", str(home))
    monkeypatch.chdir(home)
    rc = apikeys_cmd.main(list(argv))
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def cli_create(capsys, monkeypatch, home: Path, *extra: str) -> tuple[str, dict]:
    rc, out, err = run_cli(
        capsys, monkeypatch, home,
        ["create", "--label", "cli-label", "--scope", "recipe:code-fix", *extra],
    )
    assert rc == 0, (rc, err)
    if "--json" in extra:
        payload = json.loads(out)
        return payload["token"], payload["key"]
    tokens = [ln for ln in out.splitlines() if TOKEN_RE.match(ln.strip())]
    assert len(tokens) == 1, tokens
    return tokens[0].strip(), {}


def test_cli_home_ignores_mini_ork_root(capsys, monkeypatch, tmp_path):
    project = tmp_path / "project"
    engine = tmp_path / "engine"
    project.mkdir()
    engine.mkdir()
    monkeypatch.delenv("MINI_ORK_HOME", raising=False)
    monkeypatch.setenv("MINI_ORK_ROOT", str(engine))
    monkeypatch.chdir(project)
    rc = apikeys_cmd.main(
        ["create", "--label", "L", "--scope", "recipe:code-fix"]
    )
    capsys.readouterr()
    assert rc == 0
    assert (project / ".mini-ork" / "apikeys.json").is_file()
    assert not (engine / "apikeys.json").exists()
    assert not (engine / "config" / "apikeys.pepper").exists()


def test_cli_create_prints_token_once(capsys, monkeypatch, tmp_path):
    rc, out, err = run_cli(
        capsys, monkeypatch, tmp_path,
        ["create", "--label", "cli-label", "--scope", "recipe:code-fix"],
    )
    assert rc == 0
    tokens = [ln for ln in out.splitlines() if TOKEN_RE.match(ln.strip())]
    assert len(tokens) == 1
    assert out.count(tokens[0]) == 1
    assert "store it now; it cannot be shown again" in err


def test_cli_create_json(capsys, monkeypatch, tmp_path):
    token, rec = cli_create(capsys, monkeypatch, tmp_path, "--json")
    assert TOKEN_RE.match(token)
    assert "digest" not in rec and rec["status"] == "active"


def test_cli_list_json_has_no_digest(capsys, monkeypatch, tmp_path):
    token, _ = cli_create(capsys, monkeypatch, tmp_path, "--json")
    rc, out, _ = run_cli(capsys, monkeypatch, tmp_path, ["list", "--json"])
    assert rc == 0
    records = json.loads(out)
    assert isinstance(records, list)
    assert "digest" not in out
    assert token.split("_")[1] in out
    assert token not in out and secret_of(token) not in out


def test_cli_list_table_columns(capsys, monkeypatch, tmp_path):
    token, _ = cli_create(capsys, monkeypatch, tmp_path)
    rc, out, _ = run_cli(capsys, monkeypatch, tmp_path, ["list"])
    assert rc == 0
    for needle in (token.split("_")[1], "cli-label", "recipe:code-fix"):
        assert needle in out


def test_cli_revoke_exit_codes(capsys, monkeypatch, tmp_path):
    token, _ = cli_create(capsys, monkeypatch, tmp_path, "--json")
    key_id = token.split("_")[1]
    assert run_cli(capsys, monkeypatch, tmp_path, ["revoke", key_id])[0] == 0
    assert "revoked" in run_cli(capsys, monkeypatch, tmp_path, ["list"])[1]
    assert run_cli(capsys, monkeypatch, tmp_path, ["revoke", "0" * 12])[0] == 1


def test_cli_tier_exit_codes_never_prints_pepper(capsys, monkeypatch, tmp_path):
    simple = tmp_path / "simple"
    cli_create(capsys, monkeypatch, simple)
    rc, out, err = run_cli(capsys, monkeypatch, simple, ["tier"])
    assert rc == 0 and "simple" in out.lower()
    pepper = (simple / "config" / "apikeys.pepper").read_text().strip()
    assert pepper not in out + err

    broken = tmp_path / "broken"
    write_tier(broken, "secure")
    monkeypatch.setattr(apikeys, "_vault_env", lambda: FakeVaultEnv(None, None))
    assert run_cli(capsys, monkeypatch, broken, ["tier"])[0] == 1

    ready = tmp_path / "ready"
    write_tier(ready, "secure")
    monkeypatch.setattr(apikeys, "_vault_env", lambda: FakeVaultEnv(FAKE_PEPPER, None))
    rc, out, err = run_cli(capsys, monkeypatch, ready, ["tier"])
    assert rc == 0 and "secure" in out.lower()
    assert FAKE_PEPPER not in out + err


def test_cli_errors_exit_2(capsys, monkeypatch, tmp_path):
    bad_tier = tmp_path / "c1"
    write_tier(bad_tier, "bogus")
    cases = [
        (tmp_path / "u1", ["frobnicate"]),
        (tmp_path / "u2", ["create", "--scope", "recipe:code-fix"]),
        (tmp_path / "v1", ["create", "--label", "L", "--scope", "bogus"]),
        (bad_tier, ["list"]),
    ]
    for home, argv in cases:
        rc, out, err = run_cli(capsys, monkeypatch, home, argv)
        assert rc == 2, (argv, rc)
        assert err.strip(), argv
        assert "mok_" not in out


def test_cli_has_no_token_argv(capsys, monkeypatch, tmp_path):
    source = Path(apikeys_cmd.__file__).read_text()
    assert "--token" not in source
    assert run_cli(capsys, monkeypatch, tmp_path, ["verify", "mok_sometoken"])[0] == 2


def test_cli_module_guard_runs_main(tmp_path):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["MINI_ORK_HOME"] = env["MINI_ORK_ROOT"] = str(tmp_path)
    proc = subprocess.run(
        [sys.executable, "-m", "mini_ork.cli.apikeys_cmd"],
        capture_output=True, text=True, env=env, timeout=120, cwd=str(tmp_path),
    )
    assert proc.returncode == 2
    assert proc.stderr.strip()


# ── registration ────────────────────────────────────────────────────────────


def test_apikeys_registered_and_not_in_native_module_subs():
    assert "apikeys" in cli_main.SUBCOMMAND_REGISTRY
    assert "apikeys" not in cli_main._NATIVE_MODULE_SUBS


def test_registry_line_is_the_single_addition_after_reviewer_eval():
    source = Path(cli_main.__file__).read_text()
    assert source.count('registry["apikeys"]') == 1
    anchor = 'registry["reviewer-eval"] = _native_module_handler("mini_ork.cli.reviewer_eval_cmd")'
    lines = source.splitlines()
    index = next(i for i, ln in enumerate(lines) if ln.strip() == anchor)
    following = next(ln for ln in lines[index + 1:] if ln.strip())
    assert following.strip() == 'registry["apikeys"] = _native_module_handler("mini_ork.cli.apikeys_cmd")'
