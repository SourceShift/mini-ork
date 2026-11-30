"""Deploy artifacts carry the package version, not a remembered one.

The v0.11.0 release shipped with the Helm chart, its values and the simple
Compose stack still pinned to ``0.10.0``: a bump that touches only
``mini_ork/version.py`` leaves the published artifacts pointing at the
previous image. These tests pin every release tag the operator reads to
``__version__``.
"""
from __future__ import annotations

from pathlib import Path

import yaml

from mini_ork.version import __version__

ROOT = Path(__file__).resolve().parents[2]


def _yaml(relpath: str) -> dict:
    return yaml.safe_load((ROOT / relpath).read_text(encoding="utf-8"))


def test_chart_app_version_is_the_package_version():
    # Chart.yaml: appVersion is mini-ork's own version string; version tracks
    # packaging changes and may legitimately diverge.
    assert _yaml("deploy/helm/mini-ork/Chart.yaml")["appVersion"] == __version__


def test_helm_values_pin_the_release_image_tag():
    assert _yaml("deploy/helm/mini-ork/values.yaml")["image"]["tag"] == __version__


def test_simple_compose_stack_pins_the_release_image():
    text = (ROOT / "deploy/compose/docker-compose.yml").read_text(encoding="utf-8")
    assert f"image: mini-ork/server:{__version__}" in text
