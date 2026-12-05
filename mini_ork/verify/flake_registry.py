"""Per-repo flake registry (VF-K2).

The code-fix replay re-runs both sides once and lists the tests that were not
stable as ``replay["flaky"]``. That knowledge used to die with the run, so the
next run on the same repo judged the same test fresh and a two-run stability
check proved little. This module keeps it: the verifier records every replay's
flaky and observed test ids here, keyed by repo identity, and consults the
history before it accepts a replay pass.

Layout: ``$MINI_ORK_HOME/flake-registry/<repo-key>.json``. Writes take an
exclusive ``fcntl.flock`` and land via ``os.replace`` so concurrent runs on the
same repo cannot lose an increment. The module is deliberately standard-library
only and never raises out of ``record`` — a missing or unwritable registry is an
instrument failure, not a verifier failure.

Knobs:
  MO_FLAKE_REGISTRY       shadow (default) | 1/enforce | 0/off
                          A typo never enforces: unknown values fall back to
                          shadow.
  MO_FLAKE_REGISTRY_MIN   flaky observations before a test counts (default 1,
                          clamped to 1..100).

CLI: ``python -m mini_ork.verify.flake_registry --repo <dir> [--json]`` prints
the repo's record (exit 0) or exits 3 when the registry is unconfigured.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time

SCHEMA = "mini-ork.flake-registry/v1"
MODE_ENV = "MO_FLAKE_REGISTRY"          # shadow (default) | 1/enforce | 0/off
MIN_ENV = "MO_FLAKE_REGISTRY_MIN"       # flaky observations before a test counts (default 1, clamp 1..100)
MAX_RUNS_KEPT = 20                      # run ids remembered per test

_ENFORCE_VALUES = frozenset({"1", "enforce", "on", "true"})
_OFF_VALUES = frozenset({"0", "off", "false", "no"})


def _environ_dict(environ):
    """The process environment unless an explicit mapping was passed."""
    return os.environ if environ is None else environ


def mode(environ=None) -> str:
    """Return ``"shadow"``, ``"enforce"`` or ``"off"`` for ``MO_FLAKE_REGISTRY``.

    Unset, blank, and unrecognised values are ``"shadow"``: a typo must never
    turn a measurement into a veto.
    """
    raw = _environ_dict(environ).get(MODE_ENV, "")
    value = str(raw).strip().lower()
    if value in _ENFORCE_VALUES:
        return "enforce"
    if value in _OFF_VALUES:
        return "off"
    return "shadow"


def _git_output(repo_dir, *args) -> str:
    """stdout of a git command, stripped; empty on any failure."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            capture_output=True, text=True,
        )
    except (OSError, ValueError):
        return ""
    if proc.returncode != 0:
        return ""
    return (proc.stdout or "").strip()


def repo_key(repo_dir) -> tuple[str, str]:
    """Return ``(key, identity)`` for ``repo_dir``.

    Identity is the configured ``remote.origin.url`` when present, else the
    realpath of the git toplevel, else the realpath of ``repo_dir``. The key is
    the first 16 hex chars of the identity's sha256, so two checkouts of the
    same origin share one registry.
    """
    identity = _git_output(repo_dir, "config", "--get", "remote.origin.url")
    if not identity:
        toplevel = _git_output(repo_dir, "rev-parse", "--show-toplevel")
        identity = os.path.realpath(toplevel) if toplevel else os.path.realpath(str(repo_dir))
    key = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
    return key, identity


def registry_path(repo_dir, environ=None):
    """``$MINI_ORK_HOME/flake-registry/<key>.json``, or ``None`` when unconfigured."""
    home = str(_environ_dict(environ).get("MINI_ORK_HOME") or "").strip()
    if not home:
        return None
    key, _ = repo_key(repo_dir)
    return os.path.join(home, "flake-registry", key + ".json")


def _empty_record() -> dict:
    return {"schema": SCHEMA, "repo": "", "tests": {}}


def load(path) -> dict:
    """Load the registry record at ``path``.

    A missing file yields the empty record. An unreadable or malformed file
    yields the empty record with a ``"load_error"`` string so the caller can
    report it; the next ``record`` write replaces the corrupt file.
    """
    if not path:
        return _empty_record()
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return _empty_record()
    except (OSError, ValueError) as exc:
        rec = _empty_record()
        rec["load_error"] = str(exc)
        return rec
    if not isinstance(data, dict):
        rec = _empty_record()
        rec["load_error"] = "registry is not a JSON object"
        return rec
    data.setdefault("schema", SCHEMA)
    data.setdefault("repo", "")
    tests = data.get("tests")
    if not isinstance(tests, dict):
        data["tests"] = {}
    return data


def _entry(tests: dict, test_id: str) -> dict:
    entry = tests.get(test_id)
    if not isinstance(entry, dict):
        entry = {"observed": 0, "flaky_count": 0, "runs": []}
        tests[test_id] = entry
    entry.setdefault("observed", 0)
    entry.setdefault("flaky_count", 0)
    if not isinstance(entry.get("runs"), list):
        entry["runs"] = []
    return entry


def _now_utc() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())


def record(repo_dir, *, flaky, observed, run_id, environ=None):
    """Record one replay against the repo's registry.

    ``observed`` ids have their ``observed`` counter bumped; ``flaky`` ids also
    have ``flaky_count`` bumped, ``last_flaky`` stamped, and ``run_id``
    appended to a run list capped at ``MAX_RUNS_KEPT``. Returns the written
    record, or ``None`` when the registry is unconfigured or disabled. Never
    raises: an ``OSError`` is returned as ``{"error": "<msg>"}``.
    """
    env = _environ_dict(environ)
    if mode(env) == "off":
        return None
    path = registry_path(repo_dir, env)
    if path is None:
        return None
    try:
        regdir = os.path.dirname(path)
        os.makedirs(regdir, exist_ok=True)
        lock_path = path + ".lock"
        with open(lock_path, "a+", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                rec = load(path)
                rec.pop("load_error", None)
                rec["schema"] = SCHEMA
                rec["repo"] = repo_key(repo_dir)[1]
                tests = rec.get("tests")
                if not isinstance(tests, dict):
                    tests = {}
                    rec["tests"] = tests
                for test_id in observed or []:
                    _entry(tests, test_id)["observed"] += 1
                run_id = str(run_id)
                stamp = _now_utc()
                for test_id in flaky or []:
                    entry = _entry(tests, test_id)
                    entry["flaky_count"] += 1
                    entry["last_flaky"] = stamp
                    runs = entry["runs"]
                    runs.append(run_id)
                    if len(runs) > MAX_RUNS_KEPT:
                        del runs[: len(runs) - MAX_RUNS_KEPT]
                fd, tmp_path = tempfile.mkstemp(dir=regdir, prefix=".flake-", suffix=".json")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as out:
                        json.dump(rec, out, separators=(",", ":"), ensure_ascii=False)
                    os.replace(tmp_path, path)
                except BaseException:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
                    raise
                return rec
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
    except OSError as exc:
        return {"error": str(exc)}
    except Exception as exc:            # noqa: BLE001 — record() must never raise
        return {"error": str(exc)}


def _min_flaky(environ) -> int:
    raw = str(_environ_dict(environ).get(MIN_ENV, "1") or "1").strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = 1
    return max(1, min(100, value))


def known_flaky(repo_dir, test_ids, *, environ=None) -> list[str]:
    """The sorted subset of ``test_ids`` whose ``flaky_count >= MO_FLAKE_REGISTRY_MIN``."""
    env = _environ_dict(environ)
    path = registry_path(repo_dir, env)
    if path is None:
        return []
    try:
        tests = load(path).get("tests") or {}
    except OSError:
        return []
    minimum = _min_flaky(env)
    hits = []
    for test_id in test_ids or []:
        entry = tests.get(test_id)
        if isinstance(entry, dict) and entry.get("flaky_count", 0) >= minimum:
            hits.append(test_id)
    return sorted(hits)


def _main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m mini_ork.verify.flake_registry",
        description="Print the per-repo flake registry record.",
    )
    parser.add_argument("--repo", default=".", help="repository directory")
    parser.add_argument("--json", action="store_true", help="print the record as JSON")
    args = parser.parse_args(argv)

    path = registry_path(args.repo)
    if path is None:
        sys.stderr.write(
            "flake registry unconfigured: set MINI_ORK_HOME to enable it\n"
        )
        return 3
    rec = load(path)
    if args.json:
        print(json.dumps(rec, separators=(",", ":"), ensure_ascii=False))
    else:
        print(json.dumps(rec, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":              # pragma: no cover — CLI entry
    sys.exit(_main())
