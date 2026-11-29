"""Plain-language recipe builder — the terminal/CI counterpart of ``/recipe new``.

``mini_ork.recipe_author`` already turns a JSON spec into a recipe tree and
grades the draft; the Zed IDE fork and the ``draft_recipe`` MCP tool both ride
on it. This module adds the missing prompt/parse/repair loop so a caller with
only a shell (``mini-ork recipes new "<description>"``) can produce the same
kind of draft: a model turns the description into a spec (asking a few
clarifying questions when it must), the spec is validated and repaired, and the
result is drafted and graded. ``recipe_author`` is reused unmodified.

Two design points matter for safety:

* the dispatch is a seam — ``build_recipe(..., dispatch=...)`` lets every test
  run hermetically, never reaching a real provider;
* the lane fails closed — with no ``--lane`` and no configured ``planner`` lane
  this raises rather than guessing one, because a guessed lane is a silent
  spend on the wrong model.

The tier (``simple`` vs ``secure``) is not enforced here; it is read by
``load_tier`` and enforced by the CLI when a commit is requested.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from mini_ork.recipe_author import draft as _draft
from mini_ork.recipe_author import guide as _guide
from mini_ork.recipe_author import validate_spec as _validate_spec


# ─────────────────────────────────────────────────────────────────────────────
# reply parsing
# ─────────────────────────────────────────────────────────────────────────────


class BuilderReplyError(Exception):
    """A model reply that is not exactly one recognised JSON object."""


def _as_reply_object(value: Any) -> dict:
    """Validate the parsed object: exactly one of ``questions`` / ``spec``."""
    if not isinstance(value, dict):
        raise BuilderReplyError(
            "model reply must be a JSON object, got %s" % type(value).__name__
        )
    has_questions = "questions" in value
    has_spec = "spec" in value
    if has_questions and has_spec:
        raise BuilderReplyError(
            "model reply has both `questions` and `spec`; it must have exactly one"
        )
    if not has_questions and not has_spec:
        raise BuilderReplyError(
            "model reply has neither `questions` nor `spec`"
        )
    if has_questions:
        questions = value["questions"]
        if not isinstance(questions, list) or not all(
            isinstance(q, str) for q in questions
        ):
            raise BuilderReplyError("`questions` must be a list of strings")
        return {"questions": questions}
    spec = value["spec"]
    if not isinstance(spec, dict):
        raise BuilderReplyError("`spec` must be a JSON object")
    return {"spec": spec}


def parse_reply(text: str) -> dict:
    """Parse a builder reply: raw JSON, fenced JSON, or JSON wrapped in prose.

    Raises :class:`BuilderReplyError` for anything that is not exactly one of
    ``{"questions": [...]}`` / ``{"spec": {...}}``.
    """
    if not isinstance(text, str):
        raise BuilderReplyError("model reply must be text")
    stripped = text.strip()
    if not stripped:
        raise BuilderReplyError("model reply is empty")

    candidates = [stripped]
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end > start and (start != 0 or end != len(stripped) - 1):
        # Prose or a fenced block around the object: take the first `{` through
        # the matching last `}`.
        candidates.append(stripped[start : end + 1])

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, dict):
            return _as_reply_object(parsed)
    raise BuilderReplyError("model reply does not contain a JSON object")


# ─────────────────────────────────────────────────────────────────────────────
# prompt
# ─────────────────────────────────────────────────────────────────────────────


#: How much of an unparseable reply the repair prompt echoes back. A truncated
#: or prose-wrapped reply can be megabytes; the first 2,000 characters are
#: enough for the model to recognise its own output without re-sending all of it.
MAX_BAD_REPLY_QUOTE = 2000


def build_prompt(
    description: str,
    guide: dict,
    answers: list[tuple[str, str]],
    findings: list[dict] | None = None,
    previous_spec: dict | None = None,
    bad_reply: str | None = None,
) -> str:
    """The prompt asking the model for a spec (or clarifying questions).

    ``findings`` + ``previous_spec`` turn it into a repair prompt: the model
    sees what was wrong with its last attempt and must correct it.

    ``bad_reply`` is the parse-repair variant: when the previous reply was not
    valid JSON there is no spec to show, so the first
    :data:`MAX_BAD_REPLY_QUOTE` characters of the raw reply are quoted instead,
    under a clearly marked heading.
    """
    lines: list[str] = [
        "You are authoring a mini-ork task recipe.",
        "Turn the user's plain-language workflow description into a recipe spec.",
        "",
        "Description:",
        description,
        "",
        "Reply with ONLY one JSON object and nothing else. It must be exactly",
        "one of these two shapes:",
        '  {"questions": ["<1-3 short clarifying questions>"]}',
        '  {"spec": {...}}',
        "",
        "Ask questions only when the description is ambiguous about the input,",
        "the steps, or what proves success. Otherwise return a spec.",
        "",
        "Rules:",
        "- Use the fewest steps that do the job.",
        "- Every recipe needs at least one verifier, reviewer, or eval step.",
        "- Checks must be commands that exit 0 on success.",
        "- A verifier `check` must be a deterministic local command that exits 0",
        "  on success and does no network access.",
        "- Instructions say what to read, what to produce, and what not to touch.",
        "- Verifiers do not have a role; model steps do.",
        "- Step `after` references must point at earlier step ids.",
    ]
    rules = guide.get("rules") if isinstance(guide, dict) else None
    if isinstance(rules, list):
        for rule in rules:
            text = str(rule)
            if text not in "\n".join(lines):
                lines.append("- %s" % text)

    lines.extend(["", "Guide (JSON):", json.dumps(guide, indent=2)])

    if answers:
        lines.extend(["", "Answers to earlier clarifying questions:"])
        for question, answer in answers:
            lines.append("Question: %s" % question)
            lines.append("Answer: %s" % answer)

    if previous_spec is not None:
        lines.extend([
            "",
            "Your previous spec was rejected. Here it is:",
            json.dumps(previous_spec, indent=2),
        ])

    if bad_reply is not None:
        # Cap the quote: the reply can be huge, and the model only needs enough
        # to recognise its own (malformed) output. The truncation marker tells
        # it the quote is deliberately partial rather than the whole problem.
        lines.extend([
            "",
            "Your previous reply was not valid JSON. It began:",
            "----- BEGIN PREVIOUS REPLY -----",
            bad_reply[:MAX_BAD_REPLY_QUOTE],
            "----- END PREVIOUS REPLY -----",
        ])
        if len(bad_reply) > MAX_BAD_REPLY_QUOTE:
            lines.append("(truncated at %d characters)" % MAX_BAD_REPLY_QUOTE)

    if findings:
        lines.extend(["", "Problems to fix:"])
        for finding in findings:
            message = finding.get("msg") if isinstance(finding, dict) else finding
            lines.append("- %s" % message)
            fix = finding.get("fix") if isinstance(finding, dict) else None
            if fix:
                lines.append("  Fix: %s" % fix)
        lines.extend([
            "",
            "Return a corrected spec object under `spec`. Do not return the same",
            "broken spec again.",
        ])

    return "\n".join(lines) + "\n"


# ─────────────────────────────────────────────────────────────────────────────
# risk check
# ─────────────────────────────────────────────────────────────────────────────

# Case-insensitive deny patterns. Single-word entries match as whole shell
# words/tokens; phrase entries match as whitespace-normalised substrings.
_DENY_PATTERNS: tuple[str, ...] = (
    "curl",
    "wget",
    "nc",
    "ncat",
    "ssh",
    "scp",
    "rsync",
    "sudo",
    "eval",
    "rm -rf /",
    "rm -rf ~",
    "chmod 777",
    "base64 -d",
    "base64 --decode",
    "| sh",
    "| bash",
    "/dev/tcp",
)

_WORD_PATTERN = re.compile(r"^[a-z][a-z0-9]*$")


def _normalise(text: str) -> str:
    return " ".join(str(text).lower().split())


def _pattern_matches(check: str, pattern: str) -> bool:
    text = _normalise(check)
    if _WORD_PATTERN.match(pattern):
        # Whole token only: `nc` must not match `since`, `eval` must not match
        # `eval_recipe`.
        return re.search(
            r"(?<![a-z0-9_])" + re.escape(pattern) + r"(?![a-z0-9_])", text
        ) is not None
    return _normalise(pattern) in text


def risky_checks(spec: dict) -> list[dict]:
    """One ``{"step", "check", "pattern"}`` per verifier whose check is risky.

    ``pytest``, ``ruff``, ``grep``, ``test -f`` and ``python -m ...`` are local
    and deterministic, so they are never flagged. A command matching several
    deny patterns still yields exactly one entry for its step.
    """
    flagged: list[dict] = []
    steps = (spec or {}).get("steps") or []
    for step in steps:
        if not isinstance(step, dict) or step.get("type") != "verifier":
            continue
        check = step.get("check")
        if not isinstance(check, str) or not check.strip():
            continue
        for pattern in _DENY_PATTERNS:
            if _pattern_matches(check, pattern):
                flagged.append({
                    "step": step.get("id"),
                    "check": check,
                    "pattern": pattern,
                })
                break
    return flagged


# ─────────────────────────────────────────────────────────────────────────────
# result + build loop
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class BuildResult:
    """Outcome of :func:`build_recipe`.

    ``status`` is one of ``drafted``, ``needs_answers``, ``invalid``,
    ``dispatch_failed``.
    """

    status: str
    questions: list[str] = field(default_factory=list)
    spec: dict | None = None
    draft: dict | None = None
    findings: list[dict] = field(default_factory=list)
    risky: list[dict] = field(default_factory=list)
    cost_usd: float = 0.0
    model_calls: int = 0


Dispatch = Callable[[str, str], tuple[bool, str, float, str]]


def _default_dispatch(lane: str, prompt: str) -> tuple[bool, str, float, str]:
    """Real dispatch: one model call through the providers seam.

    Imported lazily so importing this module stays cheap and tests cannot reach
    a provider by accident.
    """
    from mini_ork.dispatch.providers import DispatchRequest, dispatch_model

    result = dispatch_model(
        DispatchRequest(
            model=lane,
            prompt=prompt,
            timeout_s=300.0,
            max_turns=4,
        )
    )
    return (
        bool(result.ok),
        result.text,
        float(result.cost_usd or 0.0),
        result.error,
    )


def _resolve_lane(home: Path, lane: str | None) -> str:
    if lane:
        return lane
    from mini_ork.web.recipes import load_lanes

    resolved = (load_lanes(home) or {}).get("planner") or ""
    if not resolved:
        raise ValueError("no planner lane configured; pass --lane")
    return resolved


def build_recipe(
    home: Path,
    description: str,
    *,
    answers: list[tuple[str, str]] | None = None,
    lane: str | None = None,
    ask=None,
    max_question_rounds: int = 2,
    max_repair_rounds: int = 2,
    dispatch: Dispatch | None = None,
) -> BuildResult:
    """Turn ``description`` into a validated, drafted, graded recipe.

    The loop: dispatch → parse → (questions | spec) → validate → repair →
    draft. ``cost_usd`` and ``model_calls`` sum over every dispatch.
    """
    home = Path(home)
    dispatch = dispatch or _default_dispatch
    resolved_lane = _resolve_lane(home, lane)

    guide_doc = _guide(home)
    answer_pairs: list[tuple[str, str]] = [
        (str(question), str(answer)) for question, answer in (answers or [])
    ]

    cost_usd = 0.0
    model_calls = 0
    question_rounds = 0
    repair_rounds = 0
    findings: list[dict] | None = None
    previous_spec: dict | None = None
    bad_reply: str | None = None

    while True:
        prompt = build_prompt(
            description,
            guide_doc,
            answer_pairs,
            findings=findings,
            previous_spec=previous_spec,
            bad_reply=bad_reply,
        )
        ok, text, cost, error = dispatch(resolved_lane, prompt)
        model_calls += 1
        cost_usd += float(cost or 0.0)

        if not ok:
            return BuildResult(
                status="dispatch_failed",
                findings=[{
                    "sev": "error",
                    "msg": error or "dispatch failed",
                    "fix": "check the lane and its credentials, then retry",
                }],
                cost_usd=cost_usd,
                model_calls=model_calls,
            )

        try:
            parsed = parse_reply(text)
        except BuilderReplyError as exc:
            # An unparseable reply is a repair round like any other: feed the
            # error and the offending reply back, sharing the same budget as
            # spec-validation repairs. Never let it escape — the model gets a
            # chance to fix prose-wrapped or truncated JSON.
            parse_findings = [{
                "sev": "error",
                "msg": "reply was not valid JSON: %s" % exc,
                "fix": 'reply with ONLY one JSON object: '
                       '{"questions": [...]} or {"spec": {...}}',
            }]
            if repair_rounds >= max_repair_rounds:
                return BuildResult(
                    status="invalid",
                    findings=parse_findings,
                    cost_usd=cost_usd,
                    model_calls=model_calls,
                )
            repair_rounds += 1
            findings = parse_findings
            previous_spec = None
            bad_reply = text
            continue

        bad_reply = None

        if "questions" in parsed:
            questions = [str(q) for q in parsed["questions"]]
            if ask is not None and question_rounds < max_question_rounds:
                question_rounds += 1
                for question in questions:
                    answer_pairs.append((question, str(ask(question))))
                findings = None
                previous_spec = None
                continue
            return BuildResult(
                status="needs_answers",
                questions=questions,
                cost_usd=cost_usd,
                model_calls=model_calls,
            )

        spec = parsed["spec"]
        findings = _validate_spec(spec, home)
        errors = [f for f in findings if f.get("sev") == "error"]

        if not errors:
            draft_result = _draft(home, spec)
            if draft_result.get("ok"):
                return BuildResult(
                    status="drafted",
                    spec=spec,
                    draft=draft_result,
                    findings=list(draft_result.get("warnings") or []),
                    risky=risky_checks(spec),
                    cost_usd=cost_usd,
                    model_calls=model_calls,
                )
            errors = list(draft_result.get("errors") or [])
            if not errors and draft_result.get("error"):
                errors = [{
                    "sev": "error",
                    "msg": str(draft_result["error"]),
                    "fix": "fix the spec and retry",
                }]
            if errors:
                findings = errors

        if repair_rounds >= max_repair_rounds:
            return BuildResult(
                status="invalid",
                spec=spec,
                findings=list(findings or []),
                cost_usd=cost_usd,
                model_calls=model_calls,
            )

        repair_rounds += 1
        previous_spec = spec


# ─────────────────────────────────────────────────────────────────────────────
# tier selection
# ─────────────────────────────────────────────────────────────────────────────


def load_tier(home: Path) -> str:
    """Read ``<home>/config/recipe-builder.yaml``'s ``tier``.

    A missing file means the simple tier. Anything other than ``simple`` or
    ``secure`` raises: a typo must fail closed, not quietly downgrade the
    security property the secure tier exists for.
    """
    path = Path(home) / "config" / "recipe-builder.yaml"
    if not path.is_file():
        return "simple"
    import yaml

    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # any parse failure is a config error, not a default
        raise ValueError(f"invalid recipe-builder.yaml: {exc}") from exc
    tier = data.get("tier") if isinstance(data, dict) else None
    if tier not in ("simple", "secure"):
        raise ValueError(
            "recipe-builder.yaml: tier must be 'simple' or 'secure', got %r" % (tier,)
        )
    return tier
