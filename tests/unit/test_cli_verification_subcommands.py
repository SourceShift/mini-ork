"""VF-K10b: the verification instruments are reachable as mini-ork subcommands.

The eleven tools merged on 2026-12-05 were shipped as `python -m <module>` only,
so an operator driving `bin/mini-ork` could not find them. This module pins the
contract from the kickoff: each name is in `SUBCOMMAND_REGISTRY`, dispatches its
declared module through `_native_module_handler`, stays out of the pinned
`_NATIVE_MODULE_SUBS` table, its module imports, and the top-level help mentions
it under a "Verification instruments:" block.
"""

import importlib
import re

import pytest

from mini_ork.cli.main import (
    _HELP,
    _NATIVE_MODULE_SUBS,
    _NATIVE_SUBS,
    SUBCOMMAND_REGISTRY,
)

# The kickoff's exact name -> module table.
NAME_TO_MODULE = {
    "attest": "mini_ork.certify.attestation",
    "recheck": "mini_ork.verify.recheck",
    "select": "mini_ork.verify.select",
    "candidate-matrix": "mini_ork.verify.candidate_matrix",
    "candidates": "mini_ork.cli.candidates",
    "waivers": "mini_ork.verify.waivers",
    "flakes": "mini_ork.verify.flake_registry",
    "changed-lines": "mini_ork.verify.changed_lines",
    "formal-check": "mini_ork.verify.formal_check",
    "false-rejects": "mini_ork.verify.false_reject_audit",
    "ac-graph": "mini_ork.verify.ac_graph",
}


def _instrument_region():
    """The lines of _HELP after its 'Verification instruments:' header, up to the
    next blank line. Blocks in _HELP are blank-line separated."""
    header = re.search(r"(?m)^[ \t]*Verification instruments:[ \t]*$", _HELP)
    if header is None:
        return None
    tail = _HELP[header.end():]
    cut = tail.find("\n\n")
    return tail if cut < 0 else tail[:cut]


@pytest.mark.parametrize("name", sorted(NAME_TO_MODULE))
def test_name_is_a_registered_subcommand(name):
    assert name in SUBCOMMAND_REGISTRY, f"{name} is missing from SUBCOMMAND_REGISTRY"


@pytest.mark.parametrize("name,module", sorted(NAME_TO_MODULE.items()))
def test_subcommand_dispatches_the_declared_module(name, module):
    """Registered via `_native_module_handler(<module>)`, like recipe-eval."""
    handler = SUBCOMMAND_REGISTRY[name]
    assert callable(handler), f"registry entry for {name} is not callable"
    captured = [
        cell.cell_contents
        for cell in (getattr(handler, "__closure__", None) or ())
    ]
    assert module in captured, (
        f"{name} was not registered via _native_module_handler({module!r}); "
        f"closure captured: {captured!r}"
    )


def test_names_are_absent_from_the_pinned_tables():
    assert [n for n in NAME_TO_MODULE if n in _NATIVE_MODULE_SUBS] == []
    assert [n for n in NAME_TO_MODULE if n in _NATIVE_SUBS] == []


@pytest.mark.parametrize("module", sorted(set(NAME_TO_MODULE.values())))
def test_declared_module_imports(module):
    importlib.import_module(module)


def test_help_mentions_every_name_in_the_instruments_block():
    region = _instrument_region()
    assert region is not None, "_HELP has no 'Verification instruments:' header line"
    missing = [
        name
        for name in NAME_TO_MODULE
        if re.search(rf"(?m)^  {re.escape(name)}(?![\w-])", region) is None
    ]
    assert missing == [], (
        f"names not on their own two-space-indented line inside the "
        f"Verification instruments block: {missing}"
    )
