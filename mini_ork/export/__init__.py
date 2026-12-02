"""Versioned run exports for downstream training pipelines.

The first contract is :data:`mini_ork.export.episodes.SCHEMA`
(``mini-ork.episodes/v1``): one redacted, run-grouped, evidence-labelled JSONL
record per mini-ork run, plus a manifest. It exists so an external consumer
(TraceOtter) reads mini-ork's *own* outcome data instead of guessing a run's
verdict by globbing files inside the run dir.

The exporter is deliberately transport-free and stdlib-only: building and
writing a file needs neither the TraceOtter venv nor a network round-trip.
"""

from .episodes import SCHEMA, build_record, export_episodes

__all__ = ["SCHEMA", "build_record", "export_episodes"]
