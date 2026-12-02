"""Python port of bin/mini-ork-traceotter — distill this repo's own run
trajectories with TraceOtter and surface grounded values.

Strangler-fig parity port of the thin integration wrapper. Resolves the
TraceOtter venv, runs the distill pipeline (subprocess into TraceOtter's own
env — it is a separate package), then renders analytics / skills / dataset. The
render functions read the produced OUT dir and are transcribed verbatim from the
bash so they're testable against a fixture without a live distill.

    main(argv=None) -> int   # 0 ok / 1 distill-fail / 2 not-configured
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone

import yaml

from mini_ork.export.episodes import export_episodes


def _bar():
    return "─" * 60


def render_analytics(out: str, runs: str) -> str:
    eps = [json.loads(l) for l in open(f"{out}/episodes.jsonl")]
    rep = json.load(open(f"{out}/report.json"))
    n = len(eps)
    cost = sum(e["outcome"].get("costUsd", 0) for e in eps)
    tc = sum(e["outcome"].get("toolCalls", 0) for e in eps)
    te = sum(e["outcome"].get("toolErrors", 0) for e in eps)
    st = Counter(e["outcome"]["status"] for e in eps)
    tp = Counter(str(e["outcome"]["testsPassed"]) for e in eps)
    imit = sum(1 for e in eps if e["labels"].get("shouldImitate"))
    ps = [e["labels"]["processScore"] for e in eps]
    avg = (sum(ps) / len(ps)) if ps else 0
    bar = _bar()
    lines = [
        bar,
        f" mini-ork ⟶ TraceOtter   ({n} run trajectories distilled)",
        bar,
        f" real cost         ${cost:,.2f}   (mean ${cost/n if n else 0:.3f}/run)",
        f" tool reliability  {100*(1-te/tc) if tc else 0:.1f}%  ({tc:,} calls, {te:,} errors)",
        f" outcome           completed {st.get('completed',0)} · partial {st.get('partial',0)} · failed {st.get('failed',0)}",
        f" tests (parsed)    passed {tp.get('True',0)} · failed {tp.get('False',0)} · none {tp.get('None',0)}",
        f" process_score     mean {avg:.3f}  (grounded: tool-reliability + grounding + no-fail)",
        bar,
        f" distilled skills  {rep['skills']}",
        f" SFT-ready         {rep['llamafactory']['examples']} examples  (→ train a local lane)",
        f" clean-imitate     {imit}  (would-imitate: clean completions worth training on)",
        bar,
        " next:  mini-ork traceotter skills   |   mini-ork traceotter dataset",
        f" data:  {out}/  (episodes, skills, quality report, llamafactory/)",
    ]
    return "\n".join(lines) + "\n"


def render_skills(out: str) -> str:
    s = json.load(open(f"{out}/skills.json"))
    lines = [f"# {len(s)} distilled skills (recurring procedures mined from your runs)", ""]
    for x in sorted(s, key=lambda k: -(k.get("support") or len(k.get("sourceEpisodeIds", []))))[:20]:
        n = x.get("support") or len(x.get("sourceEpisodeIds", []))
        proc = " → ".join(x.get("procedure", [])[:2])
        lines.append(f"[{n:>4} eps] {x.get('skillId','?')}: {proc[:110]}")
    return "\n".join(lines) + "\n"


def render_dataset(out: str) -> str:
    lf = json.load(open(f"{out}/report.json"))["llamafactory"]
    return (f"SFT examples: {lf['examples']}\n"
            f"dataset:      {lf['dataset']}\n"
            f"train:        {lf['train_command']}\n")


def _utc_stamp() -> str:
    return datetime.now(tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _parse_since(value: str) -> float:
    """An epoch number or ISO-8601 stamp → epoch seconds."""
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    stamp = text[:-1] + "+00:00" if text.endswith("Z") else text
    parsed = datetime.fromisoformat(stamp)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def _export_main(argv: list[str]) -> int:
    """The ``export`` verb: mini-ork's own episodes/v1 export, no venv needed."""
    parser = argparse.ArgumentParser(
        prog="mini-ork traceotter export",
        description="Write a redacted mini-ork.episodes/v1 export and manifest.",
    )
    parser.add_argument("--out", default=None,
                        help="output JSONL (default: <home>/exports/episodes-<stamp>.jsonl)")
    parser.add_argument("--since", default=None,
                        help="keep runs created at or after this epoch or ISO-8601 stamp")
    parser.add_argument("--run", action="append", default=[],
                        help="export this run id explicitly (repeatable)")
    parser.add_argument("--task-class", dest="task_class", default=None,
                        help="only runs of this task class")
    parser.add_argument("--limit", type=int, default=None,
                        help="cap the number of runs selected")
    parser.add_argument("--include-probes", dest="include_probes", action="store_true",
                        help="include probe-scorer measurement runs (excluded by default)")
    args = parser.parse_args(argv)

    home = os.environ.get("MINI_ORK_HOME") or os.path.join(os.getcwd(), ".mini-ork")
    db = os.environ.get("MINI_ORK_DB") or os.path.join(home, "state.db")
    runs = os.path.join(home, "runs")
    out = args.out or os.path.join(home, "exports", f"episodes-{_utc_stamp()}.jsonl")

    if not os.path.isfile(db):
        sys.stderr.write(f"[traceotter] database not found: {db}\n")
        return 2
    if not os.path.isdir(runs):
        sys.stderr.write(
            f"[traceotter] no runs dir at {runs} — run some mini-ork tasks first.\n"
        )
        return 2

    try:
        since = _parse_since(args.since) if args.since is not None else None
    except ValueError as exc:
        sys.stderr.write(f"[traceotter] bad --since {args.since!r}: {exc}\n")
        return 2

    try:
        os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
        manifest = export_episodes(
            db,
            runs,
            out,
            run_ids=args.run or None,
            since=since,
            task_class=args.task_class,
            limit=args.limit,
            include_probes=args.include_probes,
        )
    except (FileNotFoundError, sqlite3.OperationalError, sqlite3.DatabaseError) as exc:
        sys.stderr.write(f"[traceotter] export failed: {exc}\n")
        return 2

    counts = manifest["label_counts"]
    sys.stdout.write(
        "exported %d runs (imitate %d, negative %d, unlabelled %d); "
        "refused %d; skipped %d -> %s\n"
        % (
            manifest["exported"],
            counts["imitate"],
            counts["negative"],
            counts["unlabelled"],
            len(manifest["refused"]),
            len(manifest["skipped"]),
            out,
        )
    )
    return 0


def _load_config(home: str) -> dict:
    """``<MINI_ORK_HOME>/config/traceotter.yaml`` as a mapping.

    A missing file is an empty mapping; a file that parses to a non-mapping is
    an error the caller turns into exit 2.
    """
    path = os.path.join(home, "config", "traceotter.yaml")
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a YAML mapping")
    return data


def _configured_home(config: dict) -> str | None:
    """Env ``TRACEOTTER_HOME`` first, then the config's ``traceotter_home``.

    The result is absolute: the pipeline subprocess runs with its cwd set to
    this directory, so a relative value must not be re-resolved against it.
    """
    env_home = os.environ.get("TRACEOTTER_HOME")
    if env_home:
        return os.path.abspath(os.path.expanduser(env_home))
    configured = config.get("traceotter_home")
    if isinstance(configured, str) and configured.strip():
        return os.path.abspath(os.path.expanduser(configured))
    return None


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "export":
        return _export_main(argv[1:])

    home = os.environ.get("MINI_ORK_HOME") or os.path.join(os.getcwd(), ".mini-ork")
    home = os.path.abspath(home)
    runs = os.path.join(home, "runs")

    try:
        config = _load_config(home)
    except ValueError as exc:
        sys.stderr.write(f"[traceotter] bad config: {exc}\n")
        return 2

    export_config = config.get("export") or {}
    if not isinstance(export_config, dict):
        sys.stderr.write("[traceotter] bad config: `export` must be a mapping\n")
        return 2
    tier = export_config.get("tier", "simple")
    if tier not in ("simple", "secure"):
        sys.stderr.write(
            f"[traceotter] bad config: export tier {tier!r} must be "
            "'simple' or 'secure'\n"
        )
        return 2

    repos_allow = export_config.get("repos_allow")
    if tier == "secure":
        if not isinstance(repos_allow, list) or not repos_allow:
            sys.stderr.write(
                "[traceotter] secure tier needs a non-empty export.repos_allow\n"
            )
            return 2
        repos_allow = [str(repo) for repo in repos_allow]
    else:
        repos_allow = None

    configured_out = export_config.get("out_dir")
    if isinstance(configured_out, str) and configured_out.strip():
        out = os.path.expanduser(configured_out)
    else:
        out = os.path.join(home, "traceotter")
    # The pipeline subprocess runs with cwd=<traceotter_home>; a relative out
    # would be resolved against the TraceOtter checkout, not the caller.
    out = os.path.abspath(out)

    to = _configured_home(config)
    py = os.path.join(to, ".venv", "bin", "python") if to else None
    if not to or not (os.path.isfile(py) and os.access(py, os.X_OK)):
        sys.stderr.write(
            "[traceotter] TraceOtter not configured: set TRACEOTTER_HOME or "
            "traceotter_home in <MINI_ORK_HOME>/config/traceotter.yaml\n"
        )
        return 2
    if not os.path.isdir(runs):
        sys.stderr.write(f"[traceotter] no runs at {runs} — run some mini-ork tasks first.\n")
        return 2

    db = os.environ.get("MINI_ORK_DB") or os.path.join(home, "state.db")
    export_file = os.path.join(out, "episodes-export.jsonl")
    try:
        export_episodes(
            db,
            runs,
            export_file,
            repos_allow=repos_allow,
            private=(tier == "secure"),
        )
    except (FileNotFoundError, sqlite3.OperationalError, sqlite3.DatabaseError) as exc:
        sys.stderr.write(f"[traceotter] export failed: {exc}\n")
        return 2

    mode = argv[0] if argv else "analytics"
    src_args = ["--mini-ork-export", export_file]
    if mode == "--all":
        if tier == "secure":
            # ``repos_allow`` scopes the mini-ork export only; ``--all`` adds
            # the whole local Claude/Codex transcript corpus by design.
            sys.stderr.write(
                "[traceotter] warning: --all also ingests every "
                "~/.claude/projects and ~/.codex/sessions transcript; "
                "repos_allow filters only the mini-ork export\n"
            )
        src_args += ["--claude", os.path.expanduser("~/.claude/projects")]
        codex = os.path.expanduser("~/.codex/sessions")
        if os.path.isdir(codex):
            src_args += ["--codex", codex]
        mode = "analytics"

    sys.stderr.write(f"[traceotter] distilling {export_file} → {out} ...\n")
    try:
        proc = subprocess.run(
            [py, "-m", "traceotter.cli", "--json", "pipeline", *src_args, "--out", out],
            cwd=to,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        sys.stderr.write(f"[traceotter] could not run {py}: {exc}\n")
        return 2
    if proc.returncode != 0:
        sys.stderr.write(f"[traceotter] distill failed (rc={proc.returncode})\n")
        for line in (proc.stderr or "").splitlines()[-40:]:
            sys.stderr.write(f"{line}\n")
        return 1

    if mode == "skills":
        sys.stdout.write(render_skills(out))
    elif mode == "dataset":
        sys.stdout.write(render_dataset(out))
    else:
        sys.stdout.write(render_analytics(out, runs))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
