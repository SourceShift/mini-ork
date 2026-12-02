"""The Node packages under ``extensions/`` are adapters over published contracts.

``extensions/node`` (``@mini-ork/client``) types its REST client from a snapshot
of ``mini-ork serve``'s OpenAPI schema; ``extensions/opencode``
(``opencode-mini-ork``) registers the MCP server in OpenCode. Neither may drift
from the engine's version, ship run control by default, or carry a secret, and
the schema snapshot must still describe the routes the client's README shows.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from mini_ork.version import __version__  # noqa: E402

PACKAGES = {
    "node": REPO / "extensions" / "node",
    "opencode": REPO / "extensions" / "opencode",
}
_SECRET_RE = re.compile(r"(?i)(bearer [a-z0-9]{8,}|api[_-]?key\s*[:=]|password\s*[:=])")


def _package(name: str) -> dict:
    return json.loads((PACKAGES[name] / "package.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", sorted(PACKAGES))
def test_package_version_tracks_the_engine(name: str) -> None:
    data = _package(name)
    assert data["version"] == __version__, (
        f"extensions/{name}/package.json says {data['version']!r}; mini_ork/version.py says {__version__!r}"
    )
    assert data["license"] == "Apache-2.0"
    assert data["type"] == "module"


@pytest.mark.parametrize("name", sorted(PACKAGES))
def test_package_sources_do_not_ship_control_by_default_or_a_secret(name: str) -> None:
    sources = sorted((PACKAGES[name] / "src").glob("*.ts"))
    assert sources, name
    joined = "\n".join(p.read_text(encoding="utf-8") for p in sources if p.name != "types.ts")
    assert not _SECRET_RE.search(joined), name
    if name == "opencode":
        # --control appears only behind the opt-in env check.
        assert "MINI_ORK_OPENCODE_CONTROL" in joined
        assert joined.count("--control") == 1


def test_openapi_snapshot_describes_the_routes_the_readme_shows() -> None:
    spec = json.loads((PACKAGES["node"] / "openapi.json").read_text(encoding="utf-8"))
    paths = spec["paths"]
    assert "post" in paths["/api/v1/runs"]
    assert "get" in paths["/api/v1/runs/active"]
    assert "get" in paths["/api/v1/health"]
    body = spec["components"]["schemas"]["Body_launch_api_v1_runs_post"]
    assert set(body["required"]) == {"recipe", "kickoff_markdown"}
    readme = (PACKAGES["node"] / "README.md").read_text(encoding="utf-8")
    for route in ("/api/v1/runs/active", "/api/v1/runs"):
        assert route in readme


def test_generated_types_match_the_snapshot_paths() -> None:
    """``src/types.ts`` is generated from ``openapi.json``; both are committed together."""
    spec = json.loads((PACKAGES["node"] / "openapi.json").read_text(encoding="utf-8"))
    types = (PACKAGES["node"] / "src" / "types.ts").read_text(encoding="utf-8")
    for path in spec["paths"]:
        assert f'"{path}": {{' in types, f"{path} missing from src/types.ts; run npm run gen:types"
