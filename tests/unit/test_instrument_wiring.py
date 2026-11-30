"""Check every instrument's recorded production wiring against the code.

``mini_ork/verify/instrument_registry.py`` records, for each verification
instrument, where production actually reaches it.  This test is the check that
record never drifts: it runs the registry's static checker over this tree and
fails with a message naming the instrument when a claim stops being true.

The checker is static (``ast`` + text over production files: ``bin/*``,
``mini_ork/**/*.py``, ``recipes/*/verifiers/*.py`` and ``recipes/*/workflow.yaml``,
never ``tests/``) and
never imports an instrument, so a broken instrument cannot break the test that
says it is wired.  The three negative tests at the bottom build a fake tree
under ``tmp_path`` and prove each rule fires: an orphan gaining an import, the
host gaining a caller, and a live entry no longer naming its module.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from mini_ork.verify import instrument_registry as registry

REPO = Path(__file__).resolve().parents[2]

WIRED_STATES = ("live", "shadow", "certify-only", "opt-in", "starved")


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ── module existence, per state ──────────────────────────────────────────────

def test_non_removed_modules_exist_and_removed_modules_do_not():
    """A ``removed`` instrument's module is gone; every other module is present."""
    for inst in registry.INSTRUMENTS:
        exists = (REPO / inst.module).is_file()
        if inst.state == "removed":
            assert not exists, (
                f"{inst.key}: recorded removed, but {inst.module} is still on disk")
        else:
            assert exists, f"{inst.key}: {inst.module} does not exist"


def test_every_state_is_one_of_states():
    for inst in registry.INSTRUMENTS:
        assert inst.state in registry.STATES, (
            f"{inst.key}: state {inst.state!r} is not one of {registry.STATES}")


def test_independent_check_wiring_is_recorded_honestly():
    """⑭ runs in code-fix (codefix_terms calls hidden_checks) only with a
    kickoff independent check: opt-in. ⑫'s pool-based score() has no CLI caller
    (certify passes no candidates), so it too records only the single-pair
    code-fix form."""
    hidden = registry.by_key("⑭")
    assert hidden.state == "opt-in", hidden.state
    assert "mini_ork/certify/codefix_terms.py::evaluate" in hidden.entries, hidden.entries
    assert hidden.doc_state == (
        "code-fix when the kickoff supplies an independent check (shadow); "
        "no certify caller"
    ), hidden.doc_state

    disc = registry.by_key("⑫")
    assert disc.state == "opt-in", disc.state
    assert disc.doc_state == (
        "code-fix when the kickoff supplies an independent check (shadow); "
        "no certify caller"
    ), disc.doc_state
    assert "mini_ork/certify/oracle.py::judge" in disc.entries, disc.entries
    assert "mini_ork/certify/codefix_terms.py::evaluate" in disc.entries, disc.entries
    # codefix_terms reimplements the single-pair form without importing
    # discrimination.py, so the entry says so rather than pretending to be a
    # caller the module-reference rule can verify.
    assert disc.reimplementations == (
        "mini_ork/certify/codefix_terms.py::evaluate",
    ), disc.reimplementations
    assert "_discrimination_slot" in disc.note, disc.note


# ── Contract item 3, rule by rule ───────────────────────────────────────────

def test_wired_entries_reference_their_module_and_are_reachable():
    """live/shadow/certify-only/opt-in/starved entries exist, name the module, run."""
    wired = [i for i in registry.INSTRUMENTS if i.state in WIRED_STATES]
    failures = registry.check_wiring(REPO, instruments=wired)
    assert not failures, "\n".join(failures)


def test_host_uncalled_host_has_no_production_caller():
    """The host function is referenced by no production file but its own module."""
    host_uncalled = [i for i in registry.INSTRUMENTS if i.state == "host-uncalled"]
    assert host_uncalled, "no instrument is recorded as host-uncalled"
    failures = registry.check_wiring(REPO, instruments=host_uncalled)
    assert not failures, "\n".join(failures)


def test_orphans_have_no_production_importer():
    """No production file outside the module (or a package ``__init__``) imports it."""
    orphans = [i for i in registry.INSTRUMENTS if i.state == "orphan"]
    assert orphans, "no instrument is recorded as orphan"
    failures = registry.check_wiring(REPO, instruments=orphans)
    assert not failures, "\n".join(failures)


def test_manual_cli_entries_are_in_the_subcommand_table():
    manual = [i for i in registry.INSTRUMENTS if i.state == "manual-cli"]
    failures = registry.check_wiring(REPO, instruments=manual)
    assert not failures, "\n".join(failures)


def test_no_wiring_failures_on_this_tree():
    """The whole registry, checked in one pass."""
    failures = registry.check_wiring(REPO)
    assert not failures, "\n".join(failures)


# ── Done-When 3: the checker fails when a claim stops holding ────────────────

def test_checker_fails_when_an_orphan_gains_a_production_import(tmp_path):
    """(a) An orphan module gaining a production import must be reported by name."""
    inst = registry.by_key("sec:G07-T02")
    assert inst is not None and inst.state == "orphan"
    _write(tmp_path, inst.module, '"""orphan module"""\n')
    _write(
        tmp_path,
        "mini_ork/verify/consumer.py",
        "from mini_ork.verify import mutant_audit\n\nmutant_audit.audit()\n",
    )

    failures = registry.check_wiring(tmp_path, instruments=(inst,))

    assert any(inst.key in message and "mutant_audit" in message for message in failures), (
        f"the checker did not report the orphan gaining an importer: {failures}")


def test_checker_fails_when_the_host_gains_a_production_caller(tmp_path):
    """(b) A host-uncalled host gaining a production caller must be reported."""
    # ⑤ ⑦ ⑧ moved to ``shadow`` at mini-ork apply, so the numbered key no longer
    # names a host-uncalled instrument.  The still-uncalled promotion host keeps
    # its own row; select it by shape rather than by key so this rule stays
    # exercised whichever key the registry gives that row.
    inst = next(
        (i for i in registry.INSTRUMENTS
         if i.state == "host-uncalled" and i.module == registry.HOST_MODULE),
        None,
    )
    assert inst is not None and inst.state == "host-uncalled"
    _write(tmp_path, inst.module, '"""hackability"""\n')
    _write(
        tmp_path,
        registry.HOST_MODULE,
        "def promotion_evaluate(db, candidate):\n    return None\n",
    )
    _write(
        tmp_path,
        "mini_ork/gates/production_wire.py",
        "from mini_ork.gates.promotion_gate import promotion_evaluate\n\n"
        "promotion_evaluate('db', 'candidate')\n",
    )

    failures = registry.check_wiring(tmp_path, instruments=(inst,))

    assert any(inst.key in message and "promotion_evaluate" in message
               for message in failures), (
        f"the checker did not report the host gaining a caller: {failures}")


def test_checker_fails_when_a_live_entry_stops_referencing_its_module(tmp_path):
    """(c) A live entry whose file no longer names the module must be reported."""
    inst = registry.by_key("③")
    assert inst is not None and inst.state == "live"
    entry = inst.entries[0]
    entry_path = entry.split("::", 1)[0]
    _write(tmp_path, inst.module, '"""suite adequacy"""\n')
    _write(tmp_path, entry_path, "def main(argv=None):\n    return 0\n")

    failures = registry.check_wiring(tmp_path, instruments=(inst,))

    assert any(inst.key in message and "does not reference" in message
               for message in failures), (
        f"the checker did not report the entry no longer naming its module: {failures}")


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__]))
