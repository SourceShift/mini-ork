from __future__ import annotations

# Deterministic recheck of a finished run's verification result.
#
# Rebuild the exact tree a run verified (its pre-implementer base commit plus
# the run's patch) in a throwaway git worktree, re-run the run's own
# verification commands there, and say whether the original verdict
# REPRODUCED, DIVERGED, or could not be rechecked (UNVERIFIED).
#
# Two tiers: "local" (a temporary git worktree on this machine, default) and
# "image" (the same commands inside a container started from an image pinned
# by digest, with no network).
#
# Standard library only. No model.

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "mini-ork.recheck/v1"
REPRODUCED, DIVERGED, UNVERIFIED = "REPRODUCED", "DIVERGED", "UNVERIFIED"
PATCH_FILES = ("framework-edit.diff", "candidate.diff", "review-diff.patch")
DEFAULT_TIMEOUT_S = 900.0
_DIGEST_REF_RE = re.compile(r"^[^\s@]+@sha256:[0-9a-f]{64}$")

_EXIT_CODES = {REPRODUCED: 0, DIVERGED: 1, UNVERIFIED: 3}
_OUTPUT_TAIL_CHARS = 2000


class RecheckError(Exception):
    """A recheck could not be carried out; the report is UNVERIFIED."""


def _checked_at() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run(argv: list[str], *, cwd: str | None = None, env: dict | None = None):
    """Run a subprocess, capturing text output."""
    return subprocess.run(
        argv,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
    )


def reconstruct(target_repo: str, base: str, patch_path: str, dest: str) -> None:
    """Materialise ``base`` plus ``patch_path`` into the detached worktree ``dest``.

    Raises :class:`RecheckError` naming the step that failed.
    """
    probe = _run(["git", "-C", str(target_repo), "rev-parse", "--verify",
                  f"{base}^{{commit}}"])
    if probe.returncode != 0:
        raise RecheckError("base not in repo")

    added = _run(["git", "-C", str(target_repo), "worktree", "add", "--detach",
                  str(dest), base])
    if added.returncode != 0:
        detail = (added.stderr or added.stdout or "").strip()
        raise RecheckError(f"worktree add failed: {detail}")

    applied = _run(["git", "-C", str(dest), "apply", "--whitespace=nowarn",
                    str(patch_path)])
    if applied.returncode != 0:
        detail = (applied.stderr or applied.stdout or "").strip()
        raise RecheckError(f"git apply failed: {detail}")


def _remove_worktree(target_repo: str, dest: str) -> None:
    """Remove the throwaway worktree and its directory; never raises."""
    try:
        _run(["git", "-C", str(target_repo), "worktree", "remove", "--force",
              str(dest)])
    except OSError:
        pass
    shutil.rmtree(str(dest), ignore_errors=True)


def _command_argv(command: str, dest: str, image: str | None) -> list[str]:
    if image is None:
        return ["bash", "-c", command]
    return [
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "-v",
        f"{dest}:/w",
        "-w",
        "/w",
        image,
        "bash",
        "-c",
        command,
    ]


def _run_one(command: str, dest: str, image: str | None, timeout_s: float,
             env: dict) -> dict:
    started = time.monotonic()
    argv = _command_argv(command, dest, image)
    try:
        proc = subprocess.run(
            argv,
            cwd=dest,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired as exc:
        out = _as_text(exc.stdout) + _as_text(exc.stderr)
        return {
            "command": command,
            "rc": None,
            "seconds": time.monotonic() - started,
            "output_tail": out[-_OUTPUT_TAIL_CHARS:],
            "timeout": True,
        }
    except FileNotFoundError as exc:
        if image is not None:
            raise RecheckError("docker not available") from exc
        raise RecheckError(f"bash not available: {exc}") from exc
    out = _as_text(proc.stdout) + _as_text(proc.stderr)
    return {
        "command": command,
        "rc": proc.returncode,
        "seconds": time.monotonic() - started,
        "output_tail": out[-_OUTPUT_TAIL_CHARS:],
    }


def _as_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _read_tolerant_json(path: Path) -> dict | None:
    """Read a JSON object from ``path``, tolerating log lines around it.

    A real ``verifier_test.json`` starts with lines such as ``[test] cmd: …``
    and ends with one JSON object line. A whole-file pretty-printed document is
    accepted; otherwise the LAST line that parses as a JSON object wins, so a
    retry that appended a second verdict still reads its final result. Returns
    ``None`` when the file is missing, unreadable, or holds no JSON object.

    Mirrors :func:`mini_ork.verify.select.read_tolerant_json`; copied here
    because this module is deliberately standard-library only.
    """
    try:
        # ``errors="replace"`` keeps one stray non-UTF-8 byte (a real hazard
        # when a diff touches a latin-1 source file) from aborting the read.
        text = path.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return None

    stripped = text.strip()
    if stripped:
        try:
            whole = json.loads(stripped)
        except ValueError:
            whole = None
        if isinstance(whole, dict):
            return whole

    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def run_commands(dest: str, commands, *, image: str | None = None,
                 timeout_s: float = DEFAULT_TIMEOUT_S) -> list[dict]:
    """Run ``commands`` in ``dest``; return one record per command."""
    if image is not None and not _DIGEST_REF_RE.match(image):
        raise RecheckError("image must be pinned by digest")

    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    records = []
    for command in commands:
        records.append(_run_one(str(command), str(dest), image, timeout_s, env))
    return records


def _read_inputs(run_dir: str):
    """Read (commands, base, patch_path, original_pass, original_status)."""
    run_dir_p = Path(run_dir)

    profile_path = run_dir_p / "run_profile.json"
    if not profile_path.is_file():
        raise RecheckError("missing run_profile.json in run dir")
    # A real run_profile.json can carry leading log lines, so read it
    # tolerantly rather than assuming the whole file is JSON.
    profile = _read_tolerant_json(profile_path)
    if profile is None:
        raise RecheckError("unreadable run_profile.json: no JSON object in the file")
    commands = profile.get("verification_command") if isinstance(profile, dict) else None
    if not isinstance(commands, list) or not commands:
        raise RecheckError(
            "run_profile.json verification_command is not a non-empty list"
        )
    commands = [str(c) for c in commands if str(c).strip()]
    if not commands:
        raise RecheckError("run_profile.json verification_command has no commands")

    ref_path = run_dir_p / "pre-implementer-ref"
    if not ref_path.is_file():
        raise RecheckError("missing pre-implementer-ref")
    lines = ref_path.read_text(encoding="utf-8").splitlines()
    base = lines[0].strip() if lines else ""
    if not base:
        raise RecheckError("pre-implementer-ref is empty")

    patch_path = None
    for name in PATCH_FILES:
        candidate = run_dir_p / name
        if not candidate.is_file():
            continue
        try:
            text = candidate.read_text(encoding="utf-8")
        except OSError as exc:
            raise RecheckError(f"unreadable patch {name}: {exc}") from exc
        if text.strip():
            patch_path = candidate
            break
    if patch_path is None:
        raise RecheckError(
            "missing patch: none of " + ", ".join(PATCH_FILES) + " has content"
        )

    verdict_path = run_dir_p / "verifier_test.json"
    if not verdict_path.is_file():
        raise RecheckError("missing verifier_test.json")
    # Real verifier_test.json files begin with ``[test] …`` log lines and end
    # with one JSON object line. The last JSON object wins.
    original = _read_tolerant_json(verdict_path)
    if original is None:
        raise RecheckError("unreadable verifier_test.json: no JSON object in the file")
    if not isinstance(original, dict):
        raise RecheckError("original verdict was not a pass or a fail")
    original_pass = original.get("pass")
    original_status = original.get("status")
    if not isinstance(original_pass, bool):
        raise RecheckError("original verdict was not a pass or a fail")
    if isinstance(original_status, str) and original_status.lower() in (
        "unverified",
        "abstain",
    ):
        raise RecheckError("original verdict was not a pass or a fail")

    return commands, base, str(patch_path), original_pass, original_status


def _write_report(run_dir: str, report: dict) -> None:
    run_dir_p = Path(run_dir)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(run_dir_p), prefix=".recheck-", suffix=".json.tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_name, str(run_dir_p / "recheck.json"))
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def recheck(run_dir: str, target_repo: str, *, image: str | None = None,
            timeout_s: float = DEFAULT_TIMEOUT_S) -> dict:
    """Recheck a finished run and write ``<run_dir>/recheck.json``."""
    base = None
    patch = None
    original = {"pass": None, "status": None}
    records: list[dict] = []
    status = UNVERIFIED
    reason = "recheck did not complete"

    try:
        commands, base, patch, original_pass, original_status = _read_inputs(run_dir)
        original = {"pass": original_pass, "status": original_status}

        if image is not None and not _DIGEST_REF_RE.match(image):
            raise RecheckError("image must be pinned by digest")

        dest = tempfile.mkdtemp(prefix="mini-ork-recheck-")
        try:
            reconstruct(str(target_repo), base, patch, dest)
            records = run_commands(
                dest, commands, image=image, timeout_s=timeout_s
            )
        finally:
            _remove_worktree(str(target_repo), dest)

        if any(record.get("rc") is None for record in records):
            status = UNVERIFIED
            reason = "a verification command timed out"
        else:
            recheck_pass = all(record.get("rc") == 0 for record in records)
            if recheck_pass == original_pass:
                status = REPRODUCED
                reason = "recheck result matches the original verdict"
            else:
                status = DIVERGED
                reason = "recheck result differs from the original verdict"
    except RecheckError as exc:
        status = UNVERIFIED
        reason = str(exc)
        records = list(records)

    report = {
        "schema": SCHEMA,
        "status": status,
        "reason": reason,
        "run_dir": str(run_dir),
        "base": base,
        "patch": patch,
        "tier": "image" if image is not None else "local",
        "image": image,
        "original": original,
        "commands": records,
        "checked_at": _checked_at(),
    }
    _write_report(str(run_dir), report)
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m mini_ork.verify.recheck",
        description=(
            "Re-run a finished run's verification commands on its exact tree "
            "and report REPRODUCED, DIVERGED or UNVERIFIED."
        ),
    )
    parser.add_argument("--run-dir", required=True,
                        help="the finished run directory to recheck")
    parser.add_argument("--target-repo", required=True,
                        help="the git repository the run targeted")
    parser.add_argument("--image", default=None,
                        help="run the commands in this digest-pinned image")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S,
                        help="per-command timeout in seconds")
    args = parser.parse_args(argv)

    report = recheck(
        args.run_dir,
        args.target_repo,
        image=args.image,
        timeout_s=args.timeout,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return _EXIT_CODES.get(report["status"], 3)


if __name__ == "__main__":
    sys.exit(main())
