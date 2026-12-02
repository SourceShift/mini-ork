"""``packs/index.yaml`` is the public pack index; ``packs/<name>/`` are its packs.

The index is served raw from GitHub and consumed by ``mini-ork plugin``, so it
must parse as an index, every entry must point at a directory of this
repository that holds a valid manifest, the advertised digest must equal the
pack's canonical digest, and a pack that copies engine content must not drift
from it.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from mini_ork import packs, plugin_index  # noqa: E402

INDEX = REPO / "packs" / "index.yaml"


def _index() -> dict:
    data = yaml.safe_load(INDEX.read_text(encoding="utf-8"))
    assert isinstance(data, dict) and isinstance(data.get("packs"), dict), "index.yaml must map packs:"
    return data["packs"]


def test_every_index_entry_validates_and_points_into_this_repo():
    entries = _index()
    assert entries, "the public index lists no packs"
    for name, entry in entries.items():
        plugin_index._validate_entry("packs/index.yaml", name, entry)
        assert entry["git"] == "https://github.com/SourceShift/mini-ork.git", name
        path = packs._validate_subdir(entry["path"])
        root = REPO / path
        assert (root / packs.MANIFEST_NAME).is_file(), f"{name}: no manifest at {path}"
        manifest = packs.load_manifest(root)
        assert manifest.name == name, (manifest.name, name)
        assert manifest.version == entry.get("version"), name


def test_advertised_digest_equals_the_canonical_digest():
    for name, entry in _index().items():
        root = REPO / packs._validate_subdir(entry["path"])
        manifest = packs.load_manifest(root)
        assert packs.canonical_digest(manifest) == entry["sha256"], (
            f"{name}: index sha256 is stale; recompute with `mini-ork plugin pack` "
            f"or the snippet in docs/operator/plugins.md"
        )


@pytest.mark.parametrize("skill", ["mini-ork", "wizard"])
def test_skills_pack_is_a_byte_copy_of_the_shipped_skills(skill: str):
    shipped = (REPO / "skills" / skill / "SKILL.md").read_bytes()
    packed = (REPO / "packs" / "mini-ork-skills" / "skills" / skill / "SKILL.md").read_bytes()
    assert packed == shipped, f"packs/mini-ork-skills/skills/{skill}/SKILL.md drifted from skills/{skill}/SKILL.md"


def test_skills_pack_installs_into_a_fresh_home(tmp_path: Path):
    home = tmp_path / "home"
    rc = packs.install(str(REPO / "packs" / "mini-ork-skills"), home=home, assume_yes=True)
    assert rc == 0
    assert (home / "config" / "skills" / "mini-ork" / "SKILL.md").is_file()
    assert (home / "config" / "skills" / "wizard" / "SKILL.md").is_file()
