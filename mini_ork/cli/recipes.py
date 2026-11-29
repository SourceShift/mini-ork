"""``mini-ork recipes`` — structural integrity checks over recipe definitions.

``recipe-eval`` scores a recipe's shape (prompt sizes, missing prose, examples)
and never gates — its exit code is 0 whatever it finds. That is the right
contract for a style score, and the wrong one for the question this command
answers: **does everything a recipe points at still exist, and does it
compile?**

A recipe is a set of references — ``prompt_ref`` and ``verifier_ref`` in
``workflow.yaml`` name files beside it. Rename a prompt, delete a verifier, or
leave a dependency pointing at a node that was removed, and nothing local
notices: the recipe still parses, ``recipe-eval`` still scores it, and the
failure surfaces as a dispatch error inside a paid run. This command makes that
class of rot a red exit code instead.

    mini-ork recipes check [<recipe>…] [--json] [--strict]

Exit codes:
    0  every recipe is intact
    1  at least one finding of the severity the run considers fatal
    2  usage error, no recipes directory, or the compiler's dependencies
       (yaml, jsonschema) cannot be imported

Severity: a *dangling reference* or an *uncompilable workflow* is an error
because the recipe cannot run. An *incomplete* recipe — missing
``task_class.yaml`` or ``artifact_contract.yaml`` — is a warning: it is visible
in the inventory and runnable-or-not depending on how it is invoked, so it is
reported without failing the gate unless ``--strict`` is passed.

Two tiers: this is a repo-local static check — it reads the working tree, opens
no sockets and needs no credentials, so the simple tier and the trust-nothing
tier are the same binary. There is nothing to configure and nothing to leak.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from mini_ork import recipe_versions
from mini_ork.recipe_author import commit_draft
from mini_ork.recipe_builder import (
    build_recipe,
    load_tier,
)

HELP_TEXT = (
    "Usage: mini-ork recipes check [<recipe>...] [--json] [--strict]\n"
    "\n"
    "Structural checks over recipe definitions: every reference resolves and\n"
    "every workflow compiles. Exit 0 clean, 1 findings, 2 usage error.\n"
    "\n"
    "Arguments:\n"
    "  <recipe>   check only this recipe (repeatable); default: all of them\n"
    "\n"
    "Options:\n"
    "  --json     Emit JSON instead of a human-readable report.\n"
    "  --strict   Treat warnings (an incomplete recipe) as failures too.\n"
    "  --help     Show this help.\n"
    "\n"
    "Subcommand: new\n"
    "\n"
    "  mini-ork recipes new \"<description>\" [--from-file F] [--answers FILE]\n"
    "                           [--lane LANE] [--commit] [--yes] [--test]\n"
    "                           [--json]\n"
    "\n"
    "  Turn a plain-language workflow description into a validated, graded\n"
    "  recipe draft. Every generated verifier command is printed for review\n"
    "  before anything can be committed.\n"
    "\n"
    "  Arguments:\n"
    "    <description>  the workflow, in plain language (or use --from-file)\n"
    "\n"
    "  Options:\n"
    "    --from-file F  Read the description from a UTF-8 text file.\n"
    "    --answers F    JSON object {question: answer} pre-supplying answers.\n"
    "    --lane LANE    Model lane to use (default: the configured planner lane).\n"
    "    --commit       Promote the draft into the recipe tree.\n"
    "    --yes          Confirm the commit non-interactively (simple tier only).\n"
    "    --test         Run the committed recipe's example kickoff as a dry run.\n"
    "    --json         Emit JSON instead of a human-readable report.\n"
    "\n"
    "Subcommands: versions, diff, rollback, drafts\n"
    "\n"
    "  mini-ork recipes versions <id> [--json]\n"
    "\n"
    "  List the published tree and every backup, newest first, each with a\n"
    "  content hash.\n"
    "\n"
    "  mini-ork recipes diff <id> <a> [<b>] [--json]\n"
    "\n"
    "  Unified diff of every text file between two versions (<a> is the\n"
    "  before side; <b> defaults to current). Binary files report as\n"
    "  'binary differs'.\n"
    "\n"
    "  mini-ork recipes rollback <id> [--to <version>] [--yes] [--json]\n"
    "\n"
    "  Restore a backup (default: the newest), saving the current tree as a\n"
    "  new backup first. The restored tree must pass 'recipes check'.\n"
    "  Simple tier: needs --yes or a TTY confirmation. Secure tier: --yes is\n"
    "  refused (exit 2); a typed recipe id on a TTY is required.\n"
    "\n"
    "  mini-ork recipes drafts [--json]\n"
    "\n"
    "  For every draft: whether it is new, changed or same relative to what\n"
    "  is published.\n"
    "\n"
    "  Exit codes (versions, diff, rollback, drafts): 0 ok; 1 a failed\n"
    "  rollback or check, or an unknown version; 2 usage or an unsafe id.\n"
)

REQUIRED_FILES = ("task_class.yaml", "workflow.yaml", "artifact_contract.yaml")


def _root() -> Path:
    return Path(
        os.environ.get("MINI_ORK_ROOT") or Path(__file__).resolve().parents[2]
    )


def recipe_names(root: Path) -> list[str]:
    base = root / "recipes"
    if not base.is_dir():
        return []
    return sorted(
        entry.name
        for entry in base.iterdir()
        if entry.is_dir() and not entry.is_symlink()
    )


def _load_yaml(path: Path):
    """Parsed YAML, or the parse error. ``None`` fields are never sentinels."""
    import yaml

    try:
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}, None
    except Exception as exc:  # any failure to parse is a finding, not a pass
        return None, f"{type(exc).__name__}: {exc}"


def _compiler():
    """The real compiler; imported lazily so ``--help`` stays dependency-free.

    ``mini_ork.recovery.condition`` imports ``jsonschema`` at module scope, so
    this needs yaml *and* jsonschema. ``main`` preflights it and refuses with a
    legible message rather than reporting every recipe as uncompilable.
    """
    from mini_ork.workflow.compiler import compile_workflow

    return compile_workflow


def check_recipe(root: Path, name: str) -> list[dict]:
    """Findings for one recipe: dangling refs, unparsable files, missing files."""
    rd = root / "recipes" / name
    findings: list[dict] = []

    def add(severity: str, kind: str, detail: str, fix: str) -> None:
        findings.append(
            {"recipe": name, "severity": severity, "kind": kind,
             "detail": detail, "fix": fix}
        )

    if not rd.is_dir():
        add("error", "missing-recipe", f"recipes/{name} does not exist",
            f"create recipes/{name}/ or drop the argument")
        return findings

    wf_path = rd / "workflow.yaml"
    loaded = None
    wf_data: dict = {}
    wf_err = None
    if wf_path.is_file():
        loaded, wf_err = _load_yaml(wf_path)
        if isinstance(loaded, dict):
            wf_data = loaded

    # Two spellings of "this recipe has a task class" are loadable and in use:
    # most recipes ship `task_class.yaml`, a few (`harness-bridge`) put
    # `task_class:` at the top of workflow.yaml. tests/unit/test_docs_commands_py.py
    # pins that convention for the whole tree, so flagging the second spelling
    # would be a false positive — the kind that teaches people to ignore a gate.
    satisfied = {
        "task_class.yaml": (rd / "task_class.yaml").is_file()
        or bool(wf_data.get("task_class")),
        "artifact_contract.yaml": (rd / "artifact_contract.yaml").is_file(),
    }
    for fn in REQUIRED_FILES:
        if satisfied.get(fn) or (fn == "workflow.yaml" and wf_path.is_file()):
            continue
        add("warning", "incomplete", f"missing {fn}",
            f"create {fn} in recipes/{name}/, or declare it inline in "
            f"workflow.yaml, or document why this entry is not a full recipe")

    if wf_path.is_file():
        if wf_err is not None:
            add("error", "unparsable", f"workflow.yaml: {wf_err}",
                "fix the YAML; nothing downstream can read this recipe")
        elif not isinstance(loaded, dict):
            add("error", "unparsable",
                f"workflow.yaml: expected a mapping, got {type(loaded).__name__}",
                "the top level of workflow.yaml must be `nodes:` / `edges:`")
        else:
            for node in wf_data.get("nodes") or []:
                if not isinstance(node, dict):
                    continue
                node_name = node.get("name") or "<unnamed>"
                for key in ("prompt_ref", "verifier_ref"):
                    ref = node.get(key)
                    if not ref:
                        continue
                    if not (rd / str(ref)).is_file():
                        add("error", "dangling-ref",
                            f"node {node_name}: {key} -> {ref} does not exist",
                            f"create {ref}, or repoint {key} at the file that "
                            f"replaced it")
        # Compile last: a dangling ref is a more useful message than the
        # compiler's generic failure for the same recipe.
        if not any(f["kind"] == "unparsable" for f in findings):
            try:
                _compiler()(wf_path)
            except Exception as exc:  # any compile failure is a finding
                add("error", "uncompilable", f"{type(exc).__name__}: {exc}",
                    "fix workflow.yaml; this recipe cannot be dispatched")

    for fn in ("task_class.yaml", "artifact_contract.yaml"):
        path = rd / fn
        if path.is_file():
            data, err = _load_yaml(path)
            if err is not None:
                add("error", "unparsable", f"{fn}: {err}",
                    "fix the YAML; the loader fails closed on this file")
                continue
            if not isinstance(data, dict):
                add("error", "unparsable",
                    f"{fn}: expected a mapping, got {type(data).__name__}",
                    "the top level of this file must be a mapping")
                continue
            if fn == "task_class.yaml":
                # `artifact_contract_ref` / `default_workflow` name files the
                # same way a node's refs do; a rename dangles them just as
                # silently.
                for key in ("artifact_contract_ref", "default_workflow"):
                    ref = data.get(key)
                    if ref and not (rd / str(ref)).is_file():
                        add("error", "dangling-ref",
                            f"task_class.yaml: {key} -> {ref} does not exist",
                            f"create {ref}, or repoint {key} at the file that "
                            f"replaced it")

    return findings


def render_human(results: dict[str, list[dict]], fatal: int) -> str:
    lines = ["# recipes check", ""]
    for name, findings in results.items():
        if not findings:
            lines.append(f"✓ {name}")
            continue
        lines.append(f"✗ {name}")
        for f in findings:
            lines.append(f"  [{f['severity']}] {f['kind']}: {f['detail']}")
            lines.append(f"    Fix: {f['fix']}")
    errors = sum(1 for fs in results.values() for f in fs if f["severity"] == "error")
    warnings = sum(1 for fs in results.values() for f in fs if f["severity"] == "warning")
    lines.extend([
        "",
        f"{len(results)} recipe(s), {errors} error(s), {warnings} warning(s)"
        + (" — FAILED" if fatal else " — clean"),
    ])
    return "\n".join(lines) + "\n"


# ─────────────────────────────────────────────────────────────────────────────
# `recipes new` — plain-language builder
# ─────────────────────────────────────────────────────────────────────────────


def _home() -> Path:
    """Resolve the mini-ork home the same way the other CLIs do.

    ``$MINI_ORK_HOME`` when set, else ``<cwd>/.mini-ork``. No new env var.
    """
    value = os.environ.get("MINI_ORK_HOME", "").strip()
    return Path(value) if value else (Path.cwd() / ".mini-ork")


def _parse_new_args(
    args: list[str],
) -> tuple[dict | None, str | None]:
    """Parse ``new`` flags. Returns ``(opts, error)``; error means usage (exit 2)."""
    opts: dict = {
        "description": None,
        "from_file": None,
        "answers": None,
        "lane": None,
        "commit": False,
        "yes": False,
        "test": False,
        "json": False,
        "help": False,
    }
    positionals: list[str] = []
    value_flags = {"--from-file": "from_file", "--answers": "answers",
                   "--lane": "lane"}
    flag_flags = {"--commit": "commit", "--yes": "yes", "--test": "test",
                  "--json": "json"}
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in ("--help", "-h"):
            opts["help"] = True
            i += 1
            continue
        if arg in flag_flags:
            opts[flag_flags[arg]] = True
            i += 1
            continue
        if arg in value_flags:
            if i + 1 >= len(args):
                return None, f"{arg} needs a value"
            opts[value_flags[arg]] = args[i + 1]
            i += 2
            continue
        if arg.startswith("-") and arg != "-":
            return None, f"unknown flag: {arg}"
        positionals.append(arg)
        i += 1

    if opts["help"]:
        return opts, None
    if len(positionals) > 1:
        return None, "expected at most one description argument"
    if positionals:
        opts["description"] = positionals[0]

    if (opts["description"] is None) == (opts["from_file"] is None):
        return None, "provide exactly one of DESCRIPTION or --from-file"
    if opts["test"] and not opts["commit"]:
        return None, "--test requires --commit"
    return opts, None


def _verifier_checks(spec: dict | None) -> list[str]:
    checks: list[str] = []
    for step in (spec or {}).get("steps") or []:
        if isinstance(step, dict) and step.get("type") == "verifier":
            check = step.get("check")
            if isinstance(check, str):
                checks.append(check)
    return checks


def _draft_paths(draft: dict | None) -> list[str]:
    paths: list[str] = []
    for entry in (draft or {}).get("files") or []:
        path = entry.get("path") if isinstance(entry, dict) else entry
        if path:
            paths.append(str(path))
    return paths


def _report_human(result) -> None:
    draft = result.draft or {}
    grade = draft.get("grade") or {}
    lines = [
        "Recipe draft: %s" % draft.get("draft_id"),
        "Grade: %s (score %s)" % (grade.get("letter"), grade.get("score")),
        "",
        "Files written:",
    ]
    for path in _draft_paths(draft):
        lines.append("  %s" % path)
    lines.extend(["", "Verifier checks (review before committing):"])
    checks = _verifier_checks(result.spec)
    if checks:
        for check in checks:
            lines.append("  %s" % check)
    else:
        lines.append("  (none)")

    warnings = draft.get("warnings") or result.findings or []
    if warnings:
        lines.extend(["", "Warnings:"])
        for warning in warnings:
            message = warning.get("msg") if isinstance(warning, dict) else warning
            lines.append("  - %s" % message)

    risky = result.risky or []
    if risky:
        lines.extend(["", "⚠ Risky checks:"])
        for entry in risky:
            lines.append(
                "  - %s: %s (matched %r)"
                % (entry.get("step"), entry.get("check"), entry.get("pattern"))
            )

    lines.extend([
        "",
        "Model cost: $%.4f over %d call(s)"
        % (result.cost_usd, result.model_calls),
    ])
    sys.stdout.write("\n".join(lines) + "\n")


def _report_json(result) -> None:
    draft = result.draft or {}
    payload = {
        "status": result.status,
        "draft_id": draft.get("draft_id"),
        "grade": draft.get("grade"),
        "files": _draft_paths(draft),
        "checks": _verifier_checks(result.spec),
        "risky": result.risky or [],
        "warnings": draft.get("warnings") or result.findings or [],
        "cost_usd": result.cost_usd,
        "model_calls": result.model_calls,
    }
    sys.stdout.write(json.dumps(payload, indent=2) + "\n")


def _make_ask():
    def ask(question: str) -> str:
        sys.stderr.write("%s\n> " % question)
        sys.stderr.flush()
        try:
            return input()
        except EOFError:
            return ""
    return ask


def _typed_confirmation(draft_id: str) -> bool:
    sys.stdout.write("Type the recipe id (%s) to confirm: " % draft_id)
    sys.stdout.flush()
    try:
        typed = input()
    except EOFError:
        return False
    return typed.strip() == draft_id


def _confirm_commit(home: Path, result, *, yes: bool, interactive: bool):
    """Apply the tier commit rules; return an exit code to block, or None.

    May raise ``ValueError`` for an unreadable/invalid tier config — the caller
    turns that into exit 2.
    """
    tier = load_tier(home)
    draft = result.draft or {}
    draft_id = draft.get("draft_id")
    risky = result.risky or []

    if tier == "secure":
        if yes:
            sys.stderr.write(
                "secure tier commits need a typed confirmation\n"
            )
            return 2
        if risky:
            sys.stdout.write(
                "Commit blocked: risky verifier checks in the secure tier:\n"
            )
            for entry in risky:
                sys.stdout.write(
                    "  - %s: %s\n" % (entry.get("step"), entry.get("check"))
                )
            return 1
        if not interactive:
            sys.stderr.write(
                "secure tier commit needs an interactive typed confirmation\n"
            )
            return 1
        if not _typed_confirmation(draft_id):
            sys.stderr.write("confirmation did not match; nothing committed\n")
            return 1
    else:
        confirmed = bool(yes)
        if not confirmed and interactive:
            confirmed = _typed_confirmation(draft_id)
        if not confirmed:
            sys.stderr.write(
                "commit not confirmed: pass --yes or type the recipe id\n"
            )
            return 1

    outcome = commit_draft(home, draft_id)
    if not outcome.get("ok"):
        sys.stderr.write(
            "commit failed: %s\n" % (outcome.get("error") or outcome)
        )
        return 1
    return None


def _run_dry_test(home: Path, recipe_id: str) -> int:
    """Run the committed recipe's example kickoff with ``MINI_ORK_DRY_RUN=1``."""
    engine = Path(__file__).resolve().parents[2]
    kickoff = home / "recipes" / recipe_id / "examples" / "basic" / "kickoff.md"
    env = dict(os.environ)
    env["MINI_ORK_DRY_RUN"] = "1"
    env["MINI_ORK_HOME"] = str(home)
    return subprocess.run(
        [sys.executable, str(engine / "bin" / "mini-ork"),
         "run", recipe_id, str(kickoff)],
        env=env,
    ).returncode


def _load_answers(path: str) -> tuple[list[tuple[str, str]] | None, str | None]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return None, f"cannot read --answers {path}: {exc}"
    if not isinstance(data, dict):
        return None, "--answers must be a JSON object of question -> answer"
    return [(str(q), str(a)) for q, a in data.items()], None


def _new_main(args: list[str]) -> int:
    opts, error = _parse_new_args(args)
    if error is not None:
        sys.stderr.write(f"{error}\n")
        sys.stderr.write(HELP_TEXT)
        return 2
    assert opts is not None
    if opts["help"]:
        sys.stdout.write(HELP_TEXT)
        return 0

    description = opts["description"]
    if opts["from_file"] is not None:
        try:
            description = Path(opts["from_file"]).read_text(
                encoding="utf-8"
            ).strip()
        except (OSError, UnicodeDecodeError) as exc:
            sys.stderr.write(
                f"cannot read --from-file {opts['from_file']}: {exc}\n"
            )
            return 2
        if not description:
            sys.stderr.write("--from-file is empty\n")
            return 2

    answers: list[tuple[str, str]] = []
    if opts["answers"] is not None:
        loaded, error = _load_answers(opts["answers"])
        if error is not None:
            sys.stderr.write(f"{error}\n")
            return 2
        answers = loaded or []

    json_mode = bool(opts["json"])
    interactive = (not json_mode) and sys.stdin.isatty()
    ask = _make_ask() if interactive else None
    home = _home()

    # Load the tier and settle the secure-tier commit preconditions *before*
    # spending a model call. The refusal is knowable from the flags and the
    # tier alone, so paying for a draft first is pure waste. A bad tier config
    # also fails closed here rather than after the draft.
    try:
        tier = load_tier(home)
    except ValueError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    if tier == "secure" and opts["commit"]:
        if opts["yes"]:
            sys.stderr.write(
                "secure tier commits need a typed confirmation; drop --yes\n"
            )
            return 2
        if not interactive:
            sys.stderr.write(
                "secure tier commits need an interactive terminal\n"
            )
            sys.stdout.write(
                "Refusing before drafting: without a terminal the operator "
                "cannot review risky verifier checks or type the recipe id.\n"
            )
            return 1

    try:
        result = build_recipe(
            home,
            description,
            answers=answers,
            lane=opts["lane"],
            ask=ask,
        )
    except ValueError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    if result.status == "needs_answers":
        if json_mode:
            sys.stdout.write(json.dumps({
                "status": "needs_answers",
                "questions": result.questions,
            }) + "\n")
        else:
            sys.stdout.write(
                "More information is needed before a recipe can be drafted:\n"
            )
            for question in result.questions:
                sys.stdout.write("  - %s\n" % question)
            sys.stdout.write(
                "\nRe-run with --answers FILE (a JSON object of "
                "question -> answer).\n"
            )
        return 3

    if result.status == "invalid":
        findings = result.findings or []
        if json_mode:
            sys.stdout.write(json.dumps({
                "status": "invalid",
                "findings": findings,
                "cost_usd": result.cost_usd,
                "model_calls": result.model_calls,
            }, indent=2) + "\n")
        else:
            sys.stdout.write("Could not draft a valid recipe:\n")
            for finding in findings:
                message = (
                    finding.get("msg") if isinstance(finding, dict) else finding
                )
                sys.stdout.write("  - %s\n" % message)
        return 1

    if result.status == "dispatch_failed":
        findings = result.findings or []
        if json_mode:
            sys.stdout.write(json.dumps({
                "status": "dispatch_failed",
                "findings": findings,
                "cost_usd": result.cost_usd,
                "model_calls": result.model_calls,
            }, indent=2) + "\n")
        else:
            sys.stderr.write("Model dispatch failed:\n")
            for finding in findings:
                message = (
                    finding.get("msg") if isinstance(finding, dict) else finding
                )
                sys.stderr.write("  - %s\n" % message)
        return 4

    # drafted
    if json_mode:
        _report_json(result)
    else:
        _report_human(result)

    if not opts["commit"]:
        return 0

    try:
        blocked = _confirm_commit(
            home, result, yes=bool(opts["yes"]), interactive=interactive
        )
    except ValueError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2
    if blocked is not None:
        return blocked

    if opts["test"]:
        draft_id = (result.draft or {}).get("draft_id")
        rc = _run_dry_test(home, draft_id)
        if rc != 0:
            sys.stdout.write("dry run failed with rc %d\n" % rc)
            return 1
    return 0


# ─────────────────────────────────────────────────────────────────────────────
# `recipes versions|diff|rollback|drafts` — version history
# ─────────────────────────────────────────────────────────────────────────────


def _split_flags(
    args: list[str], value_flags: dict[str, str], bool_flags: dict[str, str]
) -> tuple[dict | None, list[str], str | None]:
    """Tiny flag parser shared by the version-history subcommands."""
    opts: dict = {name: False for name in bool_flags.values()}
    opts.update({name: None for name in value_flags.values()})
    positionals: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in ("--help", "-h"):
            opts["help"] = True
            i += 1
            continue
        if arg in bool_flags:
            opts[bool_flags[arg]] = True
            i += 1
            continue
        if arg in value_flags:
            if i + 1 >= len(args):
                return None, positionals, f"{arg} needs a value"
            opts[value_flags[arg]] = args[i + 1]
            i += 2
            continue
        if arg.startswith("-") and arg != "-":
            return None, positionals, f"unknown flag: {arg}"
        positionals.append(arg)
        i += 1
    return opts, positionals, None


def _versions_main(args: list[str]) -> int:
    opts, positionals, error = _split_flags(args, {}, {"--json": "json"})
    if error is not None:
        sys.stderr.write(f"{error}\n")
        return 2
    assert opts is not None
    if opts.get("help"):
        sys.stdout.write(HELP_TEXT)
        return 0
    if len(positionals) != 1:
        sys.stderr.write("versions needs exactly one recipe id\n")
        return 2

    recipe_id = positionals[0]
    try:
        versions = recipe_versions.list_versions(_home(), recipe_id)
    except ValueError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    if opts["json"]:
        sys.stdout.write(json.dumps(
            {"recipe": recipe_id, "versions": versions}, indent=2
        ) + "\n")
        return 0

    lines = [f"# {recipe_id} versions", ""]
    for entry in versions:
        lines.append("%-14s %s  %s" % (
            entry["version"], entry["created_at"], entry["tree_sha256"][:12]
        ))
    lines.append("")
    lines.append("%d version(s)" % len(versions))
    sys.stdout.write("\n".join(lines) + "\n")
    return 0


def _diff_main(args: list[str]) -> int:
    opts, positionals, error = _split_flags(args, {}, {"--json": "json"})
    if error is not None:
        sys.stderr.write(f"{error}\n")
        return 2
    assert opts is not None
    if opts.get("help"):
        sys.stdout.write(HELP_TEXT)
        return 0
    if len(positionals) not in (2, 3):
        sys.stderr.write("diff needs <id> <a> [<b>]\n")
        return 2

    recipe_id, a = positionals[0], positionals[1]
    b = positionals[2] if len(positionals) == 3 else "current"
    try:
        rendered = recipe_versions.diff_versions(_home(), recipe_id, a, b)
    except recipe_versions.UnknownVersion as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    except ValueError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    if opts["json"]:
        sys.stdout.write(json.dumps({
            "recipe": recipe_id, "a": a, "b": b, "diff": rendered,
        }, indent=2) + "\n")
    else:
        sys.stdout.write(rendered)
    return 0


def _confirm_rollback(recipe_id: str, *, typed_only: bool) -> bool:
    """Ask for confirmation on a TTY.

    ``typed_only`` (secure tier) requires the recipe id exactly; the simple
    tier also accepts ``y``/``yes``.
    """
    prompt = (
        "Type the recipe id (%s) to confirm rollback: " % recipe_id
        if typed_only
        else "Roll back %s? [y/id] " % recipe_id
    )
    sys.stdout.write(prompt)
    sys.stdout.flush()
    try:
        typed = input().strip()
    except EOFError:
        return False
    if typed == recipe_id:
        return True
    return (not typed_only) and typed.lower() in ("y", "yes")


def _rollback_main(args: list[str]) -> int:
    opts, positionals, error = _split_flags(
        args, {"--to": "to"}, {"--yes": "yes", "--json": "json"}
    )
    if error is not None:
        sys.stderr.write(f"{error}\n")
        return 2
    assert opts is not None
    if opts.get("help"):
        sys.stdout.write(HELP_TEXT)
        return 0
    if len(positionals) != 1:
        sys.stderr.write("rollback needs exactly one recipe id\n")
        return 2

    recipe_id = positionals[0]
    try:
        recipe_versions.validate_recipe_id(recipe_id)
    except ValueError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    home = _home()
    try:
        tier = load_tier(home)
    except ValueError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    json_mode = bool(opts["json"])
    interactive = (not json_mode) and sys.stdin.isatty()

    # Settle the tier rules before touching the tree: a refusal must not be a
    # half-performed rollback.
    if tier == "secure":
        if opts["yes"]:
            sys.stderr.write(
                "secure tier rollbacks need a typed confirmation; drop --yes\n"
            )
            return 2
        if not interactive:
            sys.stderr.write(
                "secure tier rollback needs an interactive terminal\n"
            )
            return 1
        if not _confirm_rollback(recipe_id, typed_only=True):
            sys.stderr.write("confirmation did not match; nothing rolled back\n")
            return 1
    else:
        confirmed = bool(opts["yes"])
        if not confirmed and interactive:
            confirmed = _confirm_rollback(recipe_id, typed_only=False)
        if not confirmed:
            sys.stderr.write(
                "rollback not confirmed: pass --yes or confirm on a TTY\n"
            )
            return 1

    try:
        result = recipe_versions.rollback(home, recipe_id, to=opts["to"])
    except ValueError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    if not result.get("ok"):
        if json_mode:
            sys.stdout.write(json.dumps(result, indent=2) + "\n")
        else:
            sys.stderr.write(
                "rollback failed: %s\n" % (result.get("error") or result)
            )
            for finding in result.get("findings") or []:
                detail = finding.get("detail") if isinstance(finding, dict) else finding
                sys.stderr.write("  - %s\n" % detail)
        return 1

    if json_mode:
        sys.stdout.write(json.dumps(result, indent=2) + "\n")
    else:
        sys.stdout.write(
            "Rolled back %s to %s (previous tree saved as %s)\n" % (
                recipe_id, result["restored"], result["backup_of_previous"],
            )
        )
    return 0


def _drafts_main(args: list[str]) -> int:
    opts, positionals, error = _split_flags(args, {}, {"--json": "json"})
    if error is not None:
        sys.stderr.write(f"{error}\n")
        return 2
    assert opts is not None
    if opts.get("help"):
        sys.stdout.write(HELP_TEXT)
        return 0
    if positionals:
        sys.stderr.write("drafts takes no positional arguments\n")
        return 2

    rows = recipe_versions.draft_status(_home())
    if opts["json"]:
        sys.stdout.write(json.dumps({"drafts": rows}, indent=2) + "\n")
        return 0

    lines = ["# recipe drafts", ""]
    if not rows:
        lines.append("(no drafts)")
    for row in rows:
        marker = {"new": "+", "changed": "~", "same": "="}[row["state"]]
        lines.append("%s %-32s %s" % (marker, row["recipe"], row["state"]))
    sys.stdout.write("\n".join(lines) + "\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)

    if argv and argv[0] in ("--help", "-h", "help"):
        sys.stdout.write(HELP_TEXT)
        return 0
    if argv and argv[0] == "new":
        return _new_main(argv[1:])
    # Version history must be dispatched before the unknown-subcommand guard.
    if argv and argv[0] == "versions":
        return _versions_main(argv[1:])
    if argv and argv[0] == "diff":
        return _diff_main(argv[1:])
    if argv and argv[0] == "rollback":
        return _rollback_main(argv[1:])
    if argv and argv[0] == "drafts":
        return _drafts_main(argv[1:])
    if argv and argv[0] != "check":
        sys.stderr.write(f"Unknown recipes subcommand: {argv[0]}\n")
        sys.stderr.write(HELP_TEXT)
        return 2

    json_mode = False
    strict = False
    requested: list[str] = []
    for arg in argv[1:]:
        if arg == "--json":
            json_mode = True
        elif arg == "--strict":
            strict = True
        elif arg in ("--help", "-h"):
            sys.stdout.write(HELP_TEXT)
            return 0
        elif arg.startswith("-"):
            sys.stderr.write(f"Unknown flag: {arg}\n")
            sys.stderr.write(HELP_TEXT)
            return 2
        else:
            requested.append(arg)

    root = _root()
    available = recipe_names(root)
    if not available:
        sys.stderr.write(f"no recipes directory under {root}\n")
        return 2

    names = requested or available
    try:
        _compiler()
    except Exception as exc:  # a missing dependency is not a recipe finding
        sys.stderr.write(
            f"cannot import the workflow compiler: {type(exc).__name__}: {exc}\n"
            "recipe integrity needs pyyaml + jsonschema (both are pinned in "
            "pyproject.toml)\n"
        )
        return 2
    results = {name: check_recipe(root, name) for name in names}

    errors = sum(1 for fs in results.values() for f in fs if f["severity"] == "error")
    warnings = sum(1 for fs in results.values() for f in fs if f["severity"] == "warning")
    fatal = errors > 0 or (strict and warnings > 0)

    if json_mode:
        sys.stdout.write(json.dumps({
            "verdict": "FAIL" if fatal else "PASS",
            "recipes": len(results),
            "errors": errors,
            "warnings": warnings,
            "findings": [f for fs in results.values() for f in fs],
        }, indent=2) + "\n")
    else:
        sys.stdout.write(render_human(results, fatal))
    return 1 if fatal else 0


if __name__ == "__main__":
    raise SystemExit(main())
