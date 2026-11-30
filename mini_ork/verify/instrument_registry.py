"""Where each verification instrument actually runs in production.

``docs/architecture/verification-stack.md`` used to describe ⑤ gate hackability,
⑦ oracle integrity and ⑧ judge validity as "live" at the promotion gate, while
their host — :func:`mini_ork.gates.promotion_gate.promotion_evaluate` — had no
production caller after ``222219e0`` deleted ``mini_ork/cli/promote.py``.  The
doc's state column was pinned by a hand-written map that could not tell a row
that runs from a row that does not.

This module is the one source of truth for the claim.  Each :class:`Instrument`
records the module, the symbol whose use would prove wiring, the production
entries that call it, and a ``state`` drawn from :data:`STATES`:

``live``          a shipped run path calls it, unconditionally.
``shadow``        called, but the verdict is recorded and never gates.
``certify-only``  reached only through ``mini-ork certify``.
``opt-in``        reached only when a recipe or caller declares it.
``manual-cli``    reached only from a ``mini-ork`` subcommand.
``starved``       wired, but nothing in a normal run produces its input.
``host-uncalled`` its host entry exists but nothing in production calls it.
``orphan``        no production importer outside its own module.
``removed``       the module is gone (the state records why).

The companion checker, :func:`check_wiring`, is deliberately static: it parses
production files with :mod:`ast` and reads text, and never imports the
instruments it checks.  A broken instrument therefore cannot break the test that
says it is wired — and a docstring that merely *names* a symbol is not counted
as a caller, because a docstring is a ``Constant``, not a ``Name``.
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

#: Every state an instrument may carry.
STATES = (
    "live",
    "shadow",
    "certify-only",
    "opt-in",
    "manual-cli",
    "starved",
    "host-uncalled",
    "orphan",
    "removed",
)

#: The instruments whose rows appear in the doc's state table (①–⑭).
CIRCLED = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭"

#: The ISO date the registry was created.  Every row registered so far dates
#: from it, so a row that does not name its own :attr:`Instrument.since` is
#: treated as registered then.
REGISTRY_EPOCH = "2026-11-30"

#: The host every ``host-uncalled`` instrument hangs off.
HOST_MODULE = "mini_ork/gates/promotion_gate.py"
HOST_ENTRY = "mini_ork/gates/promotion_gate.py::promotion_evaluate"

#: States whose entries are held to the full reference + reachability rule.
_WIRED_STATES = frozenset({"live", "shadow", "certify-only", "opt-in", "starved"})


@dataclass(frozen=True)
class Instrument:
    """One verification instrument and where production actually reaches it."""

    key: str
    name: str
    module: str
    symbol: str
    state: str
    entries: tuple[str, ...] = ()
    #: Entries that run this evidence by *reimplementing* it instead of
    #: importing ``module`` — e.g. the code-fix single-pair form of ⑫, which
    #: lives in ``codefix_terms`` without importing ``discrimination.py``.
    #: They are listed in ``entries`` so the "runs in" claim is backed, and
    #: must exist and be reachable, but the module-reference rule cannot hold
    #: for them: there is no import to find.
    reimplementations: tuple[str, ...] = ()
    #: ISO date (``YYYY-MM-DD``) the instrument was registered.  ``None`` means
    #: it has been there since :data:`REGISTRY_EPOCH`.
    since: str | None = None
    doc_state: str | None = None
    note: str | None = None
    override: str | None = None


#: The state cell of the doc table for each ①–⑭ row; ``None`` outside the table.
_DOC_STATE = {
    "①": "on inside certify; shadow in code-fix",
    "②": "on inside certify; shadow in code-fix",
    "③": "live",
    "④": "live",
    "⑤": "shadow at mini-ork apply (MO_PROMOTION_GUARDS; enforce quarantines; apply is default-off)",
    "⑥": "opt-in per recipe (none opts in)",
    "⑦": "shadow at mini-ork apply (MO_PROMOTION_GUARDS; enforce quarantines; apply is default-off)",
    "⑧": "shadow at mini-ork apply (MO_PROMOTION_GUARDS; enforce quarantines; apply is default-off)",
    "⑨": "live",
    "⑩": "starved — needs PROVEN + MO_OBSERVABLE_SPEC + a card; no run supplies them",
    "⑪": "removed (669c181c)",
    "⑫": "code-fix when the kickoff supplies an independent check (shadow); no certify caller",
    "⑬": "opt-in per recipe (none declares recompute)",
    "⑭": "code-fix when the kickoff supplies an independent check (shadow); no certify caller",
}


def _inst(key, name, module, symbol, state, entries=(), reimplementations=(),
          note=None, override=None, since=None):
    return Instrument(
        key=key,
        name=name,
        module=module,
        symbol=symbol,
        state=state,
        entries=tuple(entries),
        reimplementations=tuple(reimplementations),
        since=since,
        doc_state=_DOC_STATE.get(key),
        note=note,
        override=override,
    )


INSTRUMENTS: tuple[Instrument, ...] = (
    # ── the six original techniques (①–⑥) ──────────────────────────────────
    _inst(
        "①", "Metamorphic relations", "mini_ork/certify/relations.py", "check",
        "shadow",
        entries=(
            "mini_ork/certify/oracle.py::judge",
            "mini_ork/certify/codefix_terms.py::evaluate",
        ),
        note="on inside mini-ork certify (oracle.judge); shadow in code-fix "
             "(codefix_terms.evaluate → run_terms records but never changes pass).",
    ),
    _inst(
        "②", "Differential check", "mini_ork/certify/differential.py", "check",
        "shadow",
        entries=(
            "mini_ork/certify/oracle.py::judge",
            "mini_ork/certify/codefix_terms.py::evaluate",
        ),
        note="on inside mini-ork certify (oracle.judge); shadow in code-fix "
             "(codefix_terms.evaluate → run_terms records but never changes pass).",
    ),
    _inst(
        "③", "Mutation-based suite adequacy", "mini_ork/gates/suite_adequacy.py",
        "audit_suite", "live",
        entries=("recipes/code-fix/verifiers/test.py::main",),
        note="the code-fix test verifier runs it on every green suite with at "
             "least three Python mutation sites.",
    ),
    _inst(
        "④", "Non-nested level vector", "mini_ork/verify/levels.py",
        "derive_levels", "live",
        entries=("mini_ork/cli/publisher.py::publisher_node",),
        note="the publisher gates on it for recipes that declare levels.",
    ),
    _inst(
        "⑤", "Gate hackability audit", "mini_ork/gates/hackability.py",
        "promotion_check", "shadow",
        entries=(
            "mini_ork/cli/apply.py::apply_run",
            "mini_ork/gates/promotion_gate.py::instrument_guards",
        ),
        note="runs on every mini-ork apply evaluation through "
             "instrument_guards; shadow (MO_PROMOTION_GUARDS unset) records "
             "hackability but never changes the decision.",
        override="apply_run is dispatched dynamically from mini_ork/cli/main.py's "
                 "subcommand table, so a static caller search finds no importer; "
                 "apply is the production entry.",
    ),
    _inst(
        "⑥", "Declared equivalence operator", "mini_ork/verify/equivalence.py",
        "compare", "opt-in",
        entries=("mini_ork/verify/behavioral.py::run_api_check",),
        note="runs only when a recipe's observable declares an operator; no "
             "shipped recipe opts in.",
    ),
    # ── the 2026-10 review: eight more (⑦–⑭) ──────────────────────────────
    _inst(
        "⑦", "Oracle integrity audit", "mini_ork/gates/oracle_integrity.py",
        "promotion_check", "shadow",
        entries=(
            "mini_ork/cli/apply.py::apply_run",
            "mini_ork/gates/promotion_gate.py::instrument_guards",
        ),
        note="runs on every mini-ork apply evaluation through "
             "instrument_guards, including non-promote decisions (it is a "
             "producer); shadow (MO_PROMOTION_GUARDS unset) records the audit "
             "but never changes the decision. mini-ork instruments "
             "oracle-integrity remains the out-of-band producer.",
        override="apply_run is dispatched dynamically from mini_ork/cli/main.py's "
                 "subcommand table, so a static caller search finds no importer; "
                 "apply is the production entry.",
    ),
    _inst(
        "⑧", "Judge validity", "mini_ork/gates/judge_validity.py",
        "promotion_check", "shadow",
        entries=(
            "mini_ork/cli/apply.py::apply_run",
            "mini_ork/gates/promotion_gate.py::instrument_guards",
        ),
        note="runs on every mini-ork apply evaluation through "
             "instrument_guards; its own MO_JUDGE_VALIDITY shadow default "
             "records envelopes without quarantining, and MO_PROMOTION_GUARDS "
             "shadow additionally never changes the decision.",
        override="apply_run is dispatched dynamically from mini_ork/cli/main.py's "
                 "subcommand table, so a static caller search finds no importer; "
                 "apply is the production entry.",
    ),
    _inst(
        "⑨", "Reward↔evidence pairing", "mini_ork/learning/reward_audit.py",
        "classify_run", "live",
        entries=("mini_ork/learning/writeback.py::write_grpo_advantages",),
        note="every GRPO writeback pairs the reward against verifier evidence.",
    ),
    _inst(
        "⑩", "Verifier mutation discrimination",
        "mini_ork/gates/verifier_mutation.py", "autoproduce", "starved",
        entries=("mini_ork/verify/behavioral.py::main",),
        note="the producer exists, but it needs a PROVEN verdict, "
             "MO_OBSERVABLE_SPEC and a card; no shipped run supplies all three.",
    ),
    _inst(
        "⑪", "Conformal abstention", "mini_ork/gates/conformal_gate.py",
        "evaluate", "removed",
        note="removed by 669c181c; no verifier writes a confidence to calibrate on.",
    ),
    _inst(
        "⑫", "Discrimination-anchored test evidence",
        "mini_ork/certify/discrimination.py", "score", "opt-in",
        entries=(
            "mini_ork/certify/oracle.py::judge",
            "mini_ork/certify/codefix_terms.py::evaluate",
        ),
        reimplementations=("mini_ork/certify/codefix_terms.py::evaluate",),
        note="the pool-based score() is reachable only through oracle.judge("
             "candidates=...), and no CLI passes candidates, so it does not run "
             "in a shipped run. Code-fix runs the single-pair form of this "
             "evidence in shadow (base fails, patch passes) on a kickoff-supplied "
             "independent check in mini_ork/certify/codefix_terms.py::"
             "_discrimination_slot — record-only.",
    ),
    _inst(
        "⑬", "Behavioral recomputation", "mini_ork/certify/recompute.py",
        "check", "opt-in",
        entries=("mini_ork/verify/behavioral.py::run_recompute_check",),
        note="runs only when a recipe's observable declares a recompute block; "
             "no shipped recipe does.",
        override="registered as a surface handler inside "
                 "mini_ork/verify/behavioral.py itself "
                 "(`register_surface_handler(\"recompute\", "
                 "run_recompute_check)`), so no separate production module "
                 "names the function and a static external-caller search finds "
                 "none by design.",
    ),
    _inst(
        "⑭", "Hidden regenerable checks", "mini_ork/certify/hidden_checks.py",
        "plan_for", "opt-in",
        entries=(
            "mini_ork/certify/oracle.py::judge",
            "mini_ork/certify/codefix_terms.py::evaluate",
        ),
        note="no CLI caller in this repo (certify passes neither a PoC nor "
             "candidates to the oracle); opt-in in code-fix, in shadow, only "
             "when the kickoff supplies an independent check (record-only in every "
             "MO_CODEFIX_CERTIFY mode).",
    ),
    # ── the two code-fix shadow terms (⑮–⑯) ────────────────────────────────
    _inst(
        "⑮", "Certify terms in code-fix", "mini_ork/certify/codefix_terms.py",
        "run_terms", "shadow",
        entries=("recipes/code-fix/verifiers/test.py::main",),
        note="the code-fix test verifier calls the terms; shadow never gates.",
    ),
    _inst(
        "⑯", "Suite strengthening", "mini_ork/gates/suite_strengthen.py",
        "strengthen", "shadow",
        entries=("recipes/code-fix/verifiers/test.py::main",),
        note="the code-fix test verifier runs it after an INADEQUATE audit; "
             "shadow never gates.",
    ),
    # ── security instruments keyed by review id ─────────────────────────────
    _inst(
        "sec:G06-T05", "Security scan", "mini_ork/verify/security_scan.py",
        "scan_added", "live",
        entries=("recipes/code-fix/verifiers/security.py::main",),
        note="the code-fix security node runs it on every change.",
    ),
    _inst(
        "sec:G01-T03", "Dependency guard", "mini_ork/verify/dep_guard.py",
        "parse_imports", "live",
        entries=("recipes/code-fix/verifiers/dep_guard.py::main",),
        note="the code-fix dependencies node runs it on every change.",
    ),
    _inst(
        "sec:G07-T01", "Security oracle", "mini_ork/verify/security_oracle.py",
        "evaluate", "starved",
        entries=("recipes/code-fix/verifiers/security_oracle.py::main",),
        note="wired as a code-fix node, but nothing in a normal run produces "
             "the paired exploit-and-functional input it needs.",
    ),
    _inst(
        "sec:G07-T03", "Deception check", "mini_ork/verify/deception_check.py",
        "evaluate", "starved",
        entries=("recipes/code-fix/verifiers/deception.py::main",),
        note="wired as a code-fix node, but nothing in a normal run produces "
             "its input.",
    ),
    _inst(
        "sec:G05-T02", "Hypothesis cascade", "mini_ork/verify/hypothesis_cascade.py",
        "evaluate", "starved",
        entries=("recipes/code-fix/verifiers/hypothesis.py::main",),
        note="wired as a code-fix node, but nothing in a normal run produces "
             "its input.",
    ),
    # ── recorded orphans: no production importer ────────────────────────────
    _inst(
        "sec:G07-T02", "Mutant audit", "mini_ork/verify/mutant_audit.py",
        "audit", "orphan",
        note="no production file imports it; only its own module and tests "
             "reference it.",
    ),
    _inst(
        "sec:G02-T10", "Untrusted content", "mini_ork/verify/untrusted_content.py",
        "scan", "orphan",
        note="no production file imports it; only its own module and tests "
             "reference it.",
    ),
    _inst(
        "orphan:krippendorff-alpha", "Krippendorff alpha gate",
        "mini_ork/gates/krippendorff_alpha_gate.py", "check_panel_alpha", "orphan",
        note="no production file imports it; only its own module and tests "
             "reference it.",
    ),
    _inst(
        "orphan:citation-verifier-mechanical", "Mechanical citation verifier",
        "mini_ork/gates/citation_verifier_mechanical.py", "check_citations", "orphan",
        note="no production file imports it; only its own module and tests "
             "reference it.",
    ),
    _inst(
        "orphan:honest-ci", "Honest confidence-interval gate",
        "mini_ork/gates/honest_ci_gate.py", "check_ci_widths", "orphan",
        note="no production file imports it; only its own module and tests "
             "reference it (it was listed among the review snapshot's acting "
             "gates until 2026-11-30).",
    ),
    _inst(
        "orphan:committee-vote", "Committee aggregation",
        "mini_ork/verify/committee.py", "committee_vote", "orphan",
        note="a package __init__ re-export is not a caller; no production file "
             "imports it.",
    ),
    _inst(
        "orphan:reward", "Verdict reward", "mini_ork/verify/reward.py",
        "verdict_reward", "orphan",
        note="a package __init__ re-export is not a caller; no production file "
             "imports it.",
    ),
    # ── the still-uncalled remnant host ─────────────────────────────────────
    # ⑤ ⑦ ⑧ moved to ``shadow`` under the live ``mini-ork apply`` path; their
    # old host stays registered because it remains in the tree as the
    # test-facing surface, and *it* still has no production caller. Keeping the
    # row (rather than deleting the category) is what the host-uncalled check
    # tests against.
    _inst(
        "host:promotion_evaluate", "Promotion gate host (test-facing remnant)",
        "mini_ork/gates/promotion_gate.py", "promotion_evaluate", "host-uncalled",
        entries=(HOST_ENTRY,),
        note="the promote path this host served was deleted in 222219e0; it now "
             "exists for tests, calls instrument_guards with enforce semantics, "
             "and has no production caller — apply is the production caller of "
             "the guards.",
    ),
)


def by_key(key: str) -> Instrument | None:
    """The instrument recorded under ``key``, or ``None`` when unknown."""
    for instrument in INSTRUMENTS:
        if instrument.key == key:
            return instrument
    return None


def registered_on(instrument: Instrument) -> str:
    """The ISO date ``instrument`` was registered.

    A row with no :attr:`Instrument.since` has been in the registry since
    :data:`REGISTRY_EPOCH`, so that is its registration date.
    """
    return instrument.since or REGISTRY_EPOCH


def doc_states() -> dict[str, str]:
    """The doc table's state cells, for the ①–⑭ rows only."""
    return {
        instrument.key: instrument.doc_state
        for instrument in INSTRUMENTS
        if instrument.doc_state is not None
    }


# ── static wiring checker ────────────────────────────────────────────────────

def _entry_path(entry: str) -> str:
    return entry.split("::", 1)[0].split("#", 1)[0]


def _entry_symbol(entry: str) -> str | None:
    return entry.split("::", 1)[1] if "::" in entry else None


def _entry_node(entry: str) -> str | None:
    return entry.split("#", 1)[1] if "#" in entry else None


def _dotted(path: str) -> str:
    stem = path[:-3] if path.endswith(".py") else path
    return stem.replace("/", ".")


def _relative(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _production_files(root: Path) -> list[Path]:
    """``bin/*``, ``mini_ork/**/*.py``, ``recipes/*/verifiers/*.py`` and
    ``recipes/*/workflow.yaml`` — never tests."""
    files: list[Path] = []
    bin_dir = root / "bin"
    if bin_dir.is_dir():
        files.extend(sorted(p for p in bin_dir.iterdir() if p.is_file()))
    package = root / "mini_ork"
    if package.is_dir():
        files.extend(sorted(package.rglob("*.py")))
    recipes = root / "recipes"
    if recipes.is_dir():
        files.extend(sorted(recipes.glob("*/verifiers/*.py")))
        files.extend(sorted(recipes.glob("*/workflow.yaml")))
    return files


def _workflow_files(root: Path) -> list[Path]:
    recipes = root / "recipes"
    if not recipes.is_dir():
        return []
    return sorted(recipes.glob("*/workflow.yaml"))


def _parse(path: Path):
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, None
    if path.suffix != ".py":
        return source, None
    try:
        return source, ast.parse(source, filename=str(path))
    except (SyntaxError, ValueError):
        return source, None


def _package_parts(rel: str) -> list[str]:
    """The dotted-package parts of a production file's directory."""
    parent = Path(rel).parent
    if parent == Path("."):
        return []
    return parent.as_posix().split("/")


def _import_base(rel: str, node: ast.ImportFrom) -> str | None:
    """The absolute dotted module a ``from … import`` names, or ``None``."""
    if node.level:
        parts = _package_parts(rel)
        drop = node.level - 1
        if drop > len(parts):
            return None
        base = parts[: len(parts) - drop] if drop else list(parts)
        if node.module:
            base = base + node.module.split(".")
        return ".".join(base) if base else None
    return node.module


def _imported_modules(rel: str, tree, reexports: dict[str, str]) -> set[str]:
    """Absolute module paths a file imports, including relative and re-export paths.

    ``from .mutant_audit import audit`` in ``mini_ork/verify/x.py`` resolves to
    ``mini_ork.verify.mutant_audit``; ``from mini_ork.verify import committee_vote``
    resolves through the package's re-export to ``mini_ork.verify.committee``.
    """
    modules: set[str] = set()
    if tree is None:
        return modules
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base = _import_base(rel, node)
            if not base:
                continue
            modules.add(base)
            for alias in node.names:
                if alias.name and alias.name != "*":
                    modules.add(f"{base}.{alias.name}")
    for name in tuple(modules):
        source = reexports.get(name)
        if source:
            modules.add(source)
    return modules


def _reexport_map(production) -> dict[str, str]:
    """``{package.exported_name: source_module}`` from every package ``__init__``."""
    mapping: dict[str, str] = {}
    for rel, (_source, tree) in production.items():
        if tree is None or Path(rel).name != "__init__.py":
            continue
        package = ".".join(_package_parts(rel))
        if not package:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            base = _import_base(rel, node)
            if not base:
                continue
            for alias in node.names:
                if alias.name == "*":
                    continue
                public = alias.asname or alias.name
                source = (f"{base}.{alias.name}" if node.module is None else base)
                mapping[f"{package}.{public}"] = source
    return mapping


def _code_names(tree) -> set[str]:
    """Identifiers the code uses; a docstring is a Constant, never a Name.

    Imported names count: ``from x import judge`` references ``judge`` just as
    plainly as a call does.
    """
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name.isidentifier():
                    names.add(alias.name)
                if alias.asname:
                    names.add(alias.asname)
    return names


def _string_literals(tree) -> list[str]:
    """String constants the code uses, docstrings excluded.

    A docstring that merely names a symbol is prose, not a caller; a string in a
    dispatch table or a ``python3 -m`` command is a real, dynamic reference.
    """
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)):
            body = getattr(node, "body", None)
            if body and isinstance(body[0], ast.Expr):
                value = body[0].value
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    docstrings.add(id(value))
    return [
        node.value for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        and id(node) not in docstrings
    ]


def _has_token(text: str, token: str) -> bool:
    """True when ``token`` appears in ``text`` as a whole word/dotted path."""
    if "." in token:
        pattern = rf"(?<![\w.]){re.escape(token)}(?![\w.])"
    else:
        pattern = rf"(?<![\w]){re.escape(token)}(?![\w])"
    return re.search(pattern, text) is not None


def _cli_modules(root: Path) -> set[str]:
    main = root / "mini_ork/cli/main.py"
    if not main.is_file():
        return set()
    try:
        text = main.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    return set(re.findall(r'"(mini_ork\.[A-Za-z0-9_.]+)"', text))


def _node_block(text: str, node: str) -> str | None:
    lines = text.splitlines()
    start = None
    for index, line in enumerate(lines):
        match = re.match(r"^\s*-\s*name:\s*(\S+)\s*$", line)
        if match and match.group(1) == node:
            start = index
            break
    if start is None:
        return None
    block: list[str] = []
    for line in lines[start + 1:]:
        if re.match(r"^\s*-\s*name:\s*\S+\s*$", line) or line.startswith("edges:"):
            break
        block.append(line)
    return "\n".join(block)


def _verifier_ref(text: str, node: str) -> str | None:
    block = _node_block(text, node)
    if block is None:
        return None
    match = re.search(r"^\s*verifier_ref:\s*(\S+)\s*$", block, re.MULTILINE)
    return match.group(1) if match else None


def _named_by_a_workflow(root: Path, path: str) -> bool:
    """True when a recipe's ``workflow.yaml`` names this exact verifier file."""
    committed = Path(path).as_posix()
    for workflow in _workflow_files(root):
        source, _tree = _parse(workflow)
        if not source:
            continue
        for match in re.finditer(r"^\s*verifier_ref:\s*(\S+)\s*$", source, re.MULTILINE):
            referenced = _relative(root, workflow.parent / match.group(1))
            if referenced == committed:
                return True
    return False


def _references_module(rel: str, source: str | None, tree, module: str,
                       reexports: dict[str, str]) -> bool:
    """True when a file imports ``module`` or names its dotted path in code.

    A bare basename in prose is not a reference: ``levels`` in a comment must
    not keep a row green after the real import is deleted.
    """
    dotted = _dotted(module)
    if tree is not None:
        if dotted in _imported_modules(rel, tree, reexports):
            return True
        return any(_has_token(literal, dotted) for literal in _string_literals(tree))
    return _has_token(source or "", dotted)


def _mentions_symbol(rel: str, source: str | None, tree, symbol: str) -> bool:
    """True when a file mentions ``symbol`` in code or a non-docstring string."""
    if tree is not None:
        if symbol in _code_names(tree):
            return True
        return any(_has_token(literal, symbol) for literal in _string_literals(tree))
    return _has_token(source or "", symbol)


def _entry_reachable(root: Path, entry: str, production,
                     reexports: dict[str, str]) -> bool:
    path = _entry_path(entry)
    node = _entry_node(entry)
    if node is not None:
        source, _tree = _parse(root / path)
        return bool(source) and _node_block(source, node) is not None
    if path.startswith("bin/"):
        return True
    if _named_by_a_workflow(root, path):
        return True
    if _dotted(path) in _cli_modules(root):
        return True
    symbol = _entry_symbol(entry)
    if not symbol:
        return False
    dotted = _dotted(path)
    for rel, (source, tree) in production.items():
        if rel == path or tree is None:
            continue
        # The caller must import the entry's module *and* name the function;
        # a same-named identifier elsewhere proves nothing about this entry.
        if dotted not in _imported_modules(rel, tree, reexports):
            continue
        if _mentions_symbol(rel, source, tree, symbol):
            return True
    return False


def _check_orphan(inst: Instrument, production, reexports: dict[str, str]) -> list[str]:
    failures: list[str] = []
    dotted = _dotted(inst.module)
    module_path = Path(inst.module)
    for rel, (source, tree) in production.items():
        if rel == inst.module:
            continue
        candidate = Path(rel)
        if candidate.name == "__init__.py" and candidate.parent == module_path.parent:
            continue  # a package re-export is not a caller
        if tree is not None:
            referenced = dotted in _imported_modules(rel, tree, reexports)
            if not referenced:
                referenced = any(_has_token(literal, dotted)
                                 for literal in _string_literals(tree))
        else:
            referenced = _has_token(source or "", dotted)
        if referenced:
            failures.append(
                f"{inst.key} ({inst.module}): imported by {rel}, so it is not an orphan")
    return failures


def _check_host_uncalled(inst: Instrument, production) -> list[str]:
    failures: list[str] = []
    host_entries = [e for e in inst.entries if _entry_path(e) == HOST_MODULE]
    if not host_entries:
        failures.append(
            f"{inst.key} ({inst.module}): host-uncalled but no entry names {HOST_MODULE}")
    for entry in host_entries:
        symbol = _entry_symbol(entry)
        if not symbol:
            continue
        callers = sorted(
            rel for rel, (source, tree) in production.items()
            if rel != HOST_MODULE and _mentions_symbol(rel, source, tree, symbol))
        if callers:
            failures.append(
                f"{inst.key} ({inst.module}): host {symbol} is referenced by "
                f"{callers}, so it is wired — the registry must say so")
    return failures


def _check_entry(root: Path, inst: Instrument, entry: str, production,
                 reexports: dict[str, str], *, require_reference: bool = True,
                 ) -> list[str]:
    failures: list[str] = []
    path = _entry_path(entry)
    target = root / path
    if not target.is_file():
        failures.append(
            f"{inst.key} ({inst.module}): entry file {path} does not exist")
        return failures

    source, tree = _parse(target)
    references = _references_module(_relative(root, target), source, tree,
                                    inst.module, reexports)
    if not references and require_reference:
        node = _entry_node(entry)
        if node is not None:
            ref = _verifier_ref(source or "", node)
            if ref:
                ref_target = target.parent / ref
                ref_source, ref_tree = _parse(ref_target)
                references = _references_module(
                    _relative(root, ref_target), ref_source, ref_tree,
                    inst.module, reexports)
    if require_reference and not references:
        failures.append(
            f"{inst.key} ({inst.module}): entry {entry} does not reference {inst.module}")
    elif not require_reference and not references:
        # Declared as a reimplementation: there is no import to find, and the
        # note names the code-fix path that runs the equivalent evidence.
        print(f"{inst.key} ({inst.module}): {entry} reimplements this evidence; "
              f"skipping the module-reference rule")

    if inst.override:
        # Reachability for this entry is dynamic; skip the static rule and say
        # why, per Contract item 1.
        print(f"{inst.key} ({inst.module}): skipping reachability for {entry}: "
              f"{inst.override}")
    elif not _entry_reachable(root, entry, production, reexports):
        failures.append(
            f"{inst.key} ({inst.module}): entry {entry} is not reachable from any "
            f"production entry point")
    return failures


def _defined_symbols(tree) -> set[str]:
    """Names a module binds at top level: functions, classes and assignments."""
    names: set[str] = set()
    for node in getattr(tree, "body", []):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def _check_symbol(inst: Instrument, module_path: Path) -> list[str]:
    if not inst.symbol or not module_path.is_file():
        return []
    _source, tree = _parse(module_path)
    if tree is not None and inst.symbol not in _defined_symbols(tree):
        return [
            f"{inst.key} ({inst.module}): symbol {inst.symbol!r} is not defined "
            f"in the module"
        ]
    return []


def _check_manual_cli(inst: Instrument, cli_modules: set[str]) -> list[str]:
    modules = {_dotted(_entry_path(entry)) for entry in inst.entries}
    modules.add(_dotted(inst.module))
    if modules & cli_modules:
        return []
    return [
        f"{inst.key} ({inst.module}): manual-cli but none of {sorted(modules)} is in "
        f"mini_ork/cli/main.py's subcommand table"
    ]


def check_wiring(repo_root, instruments=None) -> list[str]:
    """Every wiring failure below ``repo_root``, each naming its instrument.

    ``instruments`` defaults to :data:`INSTRUMENTS`; the fake-tree tests pass a
    single instrument so only that instrument's rules run over the fixture.
    """
    root = Path(repo_root)
    registry = INSTRUMENTS if instruments is None else tuple(instruments)
    production = {}
    for path in _production_files(root):
        source, tree = _parse(path)
        production[_relative(root, path)] = (source, tree)
    # The registry itself is the map, not a caller: its entry strings name
    # every module, so scanning it would make every claim trivially "wired".
    production.pop("mini_ork/verify/instrument_registry.py", None)
    reexports = _reexport_map(production)
    cli_modules = _cli_modules(root)

    failures: list[str] = []
    for inst in registry:
        stray = [e for e in inst.reimplementations if e not in inst.entries]
        if stray:
            failures.append(
                f"{inst.key} ({inst.module}): reimplementations not listed in "
                f"entries: {stray}")
        module_path = root / inst.module
        if inst.state == "removed":
            if module_path.exists():
                failures.append(
                    f"{inst.key} ({inst.module}): recorded removed but the module "
                    f"still exists")
            continue
        if not module_path.is_file():
            failures.append(f"{inst.key} ({inst.module}): module does not exist")
            continue
        failures.extend(_check_symbol(inst, module_path))
        if inst.state == "orphan":
            failures.extend(_check_orphan(inst, production, reexports))
        if inst.state == "host-uncalled":
            failures.extend(_check_host_uncalled(inst, production))
        if inst.state in _WIRED_STATES:
            for entry in inst.entries:
                failures.extend(_check_entry(
                    root, inst, entry, production, reexports,
                    require_reference=entry not in inst.reimplementations))
        if inst.state == "manual-cli":
            failures.extend(_check_manual_cli(inst, cli_modules))
    return failures
