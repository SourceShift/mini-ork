"""Plugin marketplace: remote indexes, discovery and ``plugin pack``.

Every probe is hermetic: isolated homes under ``tmp_path``, HTTP fixtures bound
to ``127.0.0.1`` on ephemeral ports, and git sources that are local bare repos.
The CLI runs as a subprocess against the tree under test so the assertion sees
the same ``mini_ork`` package the operator would.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import re
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
MANIFEST_NAME = "mini-ork-pack.yaml"
OVER_CAP = 1024 * 1024 + 4096


# ─────────────────────────────────────────────────────────────────────────────
# helpers
# ─────────────────────────────────────────────────────────────────────────────


def run_plugin(argv, home, timeout=120):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    env["MINI_ORK_HOME"] = str(home)
    return subprocess.run(
        [sys.executable, "-m", "mini_ork.cli.plugin_cmd", *argv],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def url_cache_key(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def assert_clean_failure(proc):
    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert "Traceback" not in proc.stderr, proc.stderr
    assert proc.stderr.strip(), proc


def write_plugins_config(home, tier="simple", indexes=None):
    config = Path(home) / "config"
    config.mkdir(parents=True, exist_ok=True)
    lines = [f"tier: {tier}"]
    if indexes:
        lines.append("indexes:")
        for item in indexes:
            lines.append(f'  - url: "{item["url"]}"')
            if item.get("sha256"):
                lines.append(f'    sha256: "{item["sha256"]}"')
    (config / "plugins.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_local_index(home, packs):
    import yaml

    config = Path(home) / "config"
    config.mkdir(parents=True, exist_ok=True)
    (config / "plugin-index.yaml").write_text(
        yaml.safe_dump({"packs": packs}, sort_keys=True), encoding="utf-8"
    )


def index_entry(git, ref=None, **extra):
    entry = {"git": git}
    if ref:
        entry["ref"] = ref
    entry.update(extra)
    return entry


def write_pack(root, name, version, description=""):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    lines = [f"name: {name}\n", f"version: '{version}'\n"]
    if description:
        lines.append(f'description: "{description}"\n')
    (root / MANIFEST_NAME).write_text(
        "".join(lines)
        + "provides:\n"
        "  recipes:\n"
        "    - recipes/spec-demo\n"
        "  verifiers: []\n"
        "  skills:\n"
        "    - skills/spec-demo\n",
        encoding="utf-8",
    )
    recipe = root / "recipes" / "spec-demo"
    recipe.mkdir(parents=True, exist_ok=True)
    (recipe / "workflow.yaml").write_text(
        'version: "0.1.0"\ntask_class: spec_demo\nnodes: []\nedges: []\n',
        encoding="utf-8",
    )
    skill = root / "skills" / "spec-demo"
    skill.mkdir(parents=True, exist_ok=True)
    (skill / "SKILL.md").write_text("# demo skill\n\nNothing risky.\n", encoding="utf-8")
    return root


def make_bare_repo(tmp_path, name, version, description=""):
    work = write_pack(tmp_path / f"work-{name}", name, version, description)
    bare = tmp_path / f"{name}.git"
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(bare)],
        check=True,
        capture_output=True,
    )
    for argv in (
        ["git", "init", "-b", "main"],
        ["git", "add", "-A"],
        [
            "git",
            "-c",
            "user.email=spec@example.invalid",
            "-c",
            "user.name=spec",
            "commit",
            "-m",
            name,
        ],
        ["git", "push", "--quiet", str(bare), "main"],
    ):
        subprocess.run(argv, cwd=str(work), check=True, capture_output=True)
    commit = subprocess.run(
        ["git", "-C", str(bare), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return {"bare": bare, "commit": commit, "digest": manifest_digest(work)}


def manifest_digest(pack_root):
    from mini_ork.packs import canonical_digest, load_manifest

    return canonical_digest(load_manifest(Path(pack_root)))


def installed_pack_names(home):
    proc = run_plugin(["list", "--json"], home)
    assert proc.returncode == 0, proc.stderr
    return set(json.loads(proc.stdout))


class _StubHandler(http.server.BaseHTTPRequestHandler):
    routes: dict = {}

    def do_GET(self):  # noqa: N802 - http.server API
        route = self.routes.get(self.path)
        if route is None:
            self.send_error(404, "no route")
            return
        self.send_response(route["status"])
        for key, value in route.get("headers", {}).items():
            self.send_header(key, value)
        body = route["body"]
        self.send_header("Content-Type", "text/yaml")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def log_message(self, *args):
        pass


class StubServer:
    def __init__(self):
        handler = type("_Handler", (_StubHandler,), {"routes": {}})
        self._routes = handler.routes
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._started = False

    def serve(self, path, body, status=200, headers=None):
        self._routes[path] = {
            "status": status,
            "body": body,
            "headers": headers or {},
        }

    def serve_yaml(self, path, packs):
        import yaml

        body = yaml.safe_dump({"packs": packs}, sort_keys=True).encode("utf-8")
        self.serve(path, body)
        return body

    def redirect(self, path, location):
        self.serve(path, b"", status=302, headers={"Location": location})

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def start(self):
        self._thread.start()
        self._started = True

    def stop(self):
        if not self._started:
            return
        self._started = False
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=10)


def build_home(base, tier="simple", server=None, paths=(), pins=None, local_packs=None):
    home = Path(base) / "home"
    indexes = []
    for path in paths:
        item = {"url": server.url(path)}
        if pins and path in pins:
            item["sha256"] = pins[path]
        indexes.append(item)
    write_plugins_config(home, tier=tier, indexes=indexes)
    if local_packs:
        write_local_index(home, local_packs)
    return home


@pytest.fixture
def server():
    stub = StubServer()
    stub.start()
    try:
        yield stub
    finally:
        stub.stop()


# ─────────────────────────────────────────────────────────────────────────────
# Done When 1 — search across both fixtures and the local index
# ─────────────────────────────────────────────────────────────────────────────


def test_search_lists_local_and_both_remotes_with_sources_and_terms(server, tmp_path):
    alpha = make_bare_repo(tmp_path, "alpha-pack", "1.0.0")
    beta = make_bare_repo(tmp_path, "beta-pack", "1.1.0")
    local = make_bare_repo(tmp_path, "local-pack", "1.0.0")
    server.serve_yaml(
        "/index-a.yaml",
        {
            "alpha-pack": index_entry(
                str(alpha["bare"]),
                description="auroc-delta",
                tags=["quanta-flag"],
                version="1.0.0",
            )
        },
    )
    server.serve_yaml(
        "/index-b.yaml",
        {
            "beta-pack": index_entry(
                str(beta["bare"]),
                description="boreal-wind",
                tags=["tessera-mark"],
                version="1.1.0",
            )
        },
    )
    home = build_home(
        tmp_path,
        server=server,
        paths=("/index-a.yaml", "/index-b.yaml"),
        local_packs={
            "local-pack": index_entry(str(local["bare"]), description="cordate-leaf")
        },
    )

    listing = run_plugin(["search"], home)
    assert listing.returncode == 0, listing.stderr
    for name in ("alpha-pack", "beta-pack", "local-pack"):
        assert name in listing.stdout, listing.stdout
    assert "index-a.yaml" in listing.stdout
    assert "index-b.yaml" in listing.stdout

    assert "alpha-pack" in run_plugin(["search", "alpha-pack"], home).stdout
    assert "alpha-pack" in run_plugin(["search", "auroc-delta"], home).stdout
    assert "alpha-pack" in run_plugin(["search", "quanta-flag"], home).stdout
    assert "alpha-pack" in run_plugin(["search", "AUROC-DELTA"], home).stdout
    filtered = run_plugin(["search", "alpha-pack"], home)
    assert "beta-pack" not in filtered.stdout

    as_json = run_plugin(["search", "--json"], home)
    assert as_json.returncode == 0, as_json.stderr
    payload = json.loads(as_json.stdout)
    assert isinstance(payload, list) and all(isinstance(row, dict) for row in payload)


def test_search_marks_installed_version_from_the_lock(server, tmp_path):
    alpha = make_bare_repo(tmp_path, "alpha-pack", "1.0.0")
    server.serve_yaml(
        "/index-a.yaml",
        {"alpha-pack": index_entry(str(alpha["bare"]), version="1.0.0")},
    )
    home = build_home(tmp_path, server=server, paths=("/index-a.yaml",))

    installed = write_pack(tmp_path / "installed", "alpha-pack", "4.2.7")
    inst = run_plugin(["install", str(installed), "--yes"], home)
    assert inst.returncode == 0, inst.stderr
    assert "alpha-pack" in installed_pack_names(home)

    proc = run_plugin(["search", "alpha-pack"], home)
    assert proc.returncode == 0, proc.stderr
    assert "4.2.7" in proc.stdout, proc.stdout


def test_search_distinguishes_pinned_from_unpinned(server, tmp_path):
    pinned = make_bare_repo(tmp_path, "pinned-pack", "3.0.0")
    loose = make_bare_repo(tmp_path, "loose-pack", "1.0.0")
    server.serve_yaml(
        "/pins.yaml",
        {
            "pinned-pack": index_entry(
                str(pinned["bare"]), ref=pinned["commit"], sha256=pinned["digest"]
            ),
            "loose-pack": index_entry(str(loose["bare"])),
        },
    )
    home = build_home(tmp_path, server=server, paths=("/pins.yaml",))

    proc = run_plugin(["search"], home)
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    pinned_line = next(line for line in lines if "pinned-pack" in line)
    loose_line = next(line for line in lines if "loose-pack" in line)
    assert "unpinned" not in pinned_line.lower()
    assert "unpinned" in loose_line.lower()

    data = json.loads(run_plugin(["search", "--json"], home).stdout)
    by_name = {row["name"]: row for row in data}
    assert by_name["pinned-pack"]["pinned"] is True
    assert by_name["loose-pack"]["pinned"] is False


# ─────────────────────────────────────────────────────────────────────────────
# Done When 2 — tiered name precedence
# ─────────────────────────────────────────────────────────────────────────────


def test_duplicate_name_is_shadowed_in_simple_and_fatal_in_secure(server, tmp_path):
    duo_a = make_bare_repo(tmp_path, "duo-pack", "2.0.0")
    duo_b = make_bare_repo(tmp_path, "duo-pack-b", "9.9.9")
    body_a = server.serve_yaml(
        "/dup-a.yaml",
        {
            "duo-pack": index_entry(
                str(duo_a["bare"]),
                ref=duo_a["commit"],
                sha256=duo_a["digest"],
                description="duo-first-note",
            )
        },
    )
    body_b = server.serve_yaml(
        "/dup-b.yaml",
        {
            "duo-pack": index_entry(
                str(duo_b["bare"]),
                ref=duo_b["commit"],
                sha256=duo_b["digest"],
                description="duo-second-note",
            )
        },
    )

    simple = build_home(
        tmp_path / "simple",
        server=server,
        paths=("/dup-a.yaml", "/dup-b.yaml"),
    )
    proc = run_plugin(["search", "duo-pack"], simple)
    assert proc.returncode == 0, proc.stderr
    combined = proc.stdout + proc.stderr
    assert "duo-first-note" in combined
    assert "shadowed" in combined.lower()
    assert "dup-b.yaml" in combined

    secure = build_home(
        tmp_path / "secure",
        tier="secure",
        server=server,
        paths=("/dup-a.yaml", "/dup-b.yaml"),
        pins={
            "/dup-a.yaml": sha256_hex(body_a),
            "/dup-b.yaml": sha256_hex(body_b),
        },
    )
    assert_clean_failure(run_plugin(["search", "duo-pack"], secure))


def test_local_index_wins_over_remote(server, tmp_path):
    alpha = make_bare_repo(tmp_path, "alpha-pack", "1.0.0")
    local = make_bare_repo(tmp_path, "local-pack", "1.0.0")
    server.serve_yaml(
        "/index-a.yaml",
        {"alpha-pack": index_entry(str(alpha["bare"]), description="auroc-delta")},
    )
    home = build_home(
        tmp_path,
        server=server,
        paths=("/index-a.yaml",),
        local_packs={
            "alpha-pack": index_entry(str(local["bare"]), description="cordate-leaf")
        },
    )
    proc = run_plugin(["info", "alpha-pack"], home)
    assert proc.returncode == 0, proc.stderr
    assert "cordate-leaf" in proc.stdout
    assert "auroc-delta" not in proc.stdout


# ─────────────────────────────────────────────────────────────────────────────
# Done When 3 — sha256 pin rules
# ─────────────────────────────────────────────────────────────────────────────


def test_secure_requires_a_pin_and_a_wrong_pin_refuses_in_both_tiers(server, tmp_path):
    repo = make_bare_repo(tmp_path, "pinned-pack", "1.0.0")
    body = server.serve_yaml(
        "/pinned.yaml",
        {
            "pinned-pack": index_entry(
                str(repo["bare"]), ref=repo["commit"], sha256=repo["digest"]
            )
        },
    )
    correct = sha256_hex(body)

    unpinned = build_home(
        tmp_path / "unpinned",
        tier="secure",
        server=server,
        paths=("/pinned.yaml",),
    )
    assert_clean_failure(run_plugin(["search"], unpinned))

    for tier in ("simple", "secure"):
        good = build_home(
            tmp_path / f"good-{tier}",
            tier=tier,
            server=server,
            paths=("/pinned.yaml",),
            pins={"/pinned.yaml": correct},
        )
        ok = run_plugin(["search", "pinned-pack"], good)
        assert ok.returncode == 0, ok.stderr
        assert "pinned-pack" in ok.stdout

    for tier in ("simple", "secure"):
        bad = build_home(
            tmp_path / f"bad-{tier}",
            tier=tier,
            server=server,
            paths=("/pinned.yaml",),
            pins={"/pinned.yaml": "0" * 64},
        )
        proc = run_plugin(["search", "pinned-pack"], bad)
        assert "pinned-pack" not in proc.stdout + proc.stderr
        assert "Traceback" not in proc.stderr
        if tier == "secure":
            # The secure tier makes a mismatch a config error, not a skip.
            assert proc.returncode == 2, proc.stdout + proc.stderr
            assert proc.stderr.strip()


# ─────────────────────────────────────────────────────────────────────────────
# Done When 4 — fetch guards
# ─────────────────────────────────────────────────────────────────────────────


def test_redirect_is_not_followed(server, tmp_path):
    repo = make_bare_repo(tmp_path, "redirected-pack", "1.0.0")
    server.serve_yaml(
        "/final.yaml", {"redirected-pack": index_entry(str(repo["bare"]))}
    )
    server.redirect("/index-r.yaml", server.url("/final.yaml"))
    home = build_home(tmp_path, server=server, paths=("/index-r.yaml",))

    proc = run_plugin(["search", "redirected-pack"], home)
    assert "redirected-pack" not in proc.stdout + proc.stderr
    assert "Traceback" not in proc.stderr


def test_over_one_mib_body_is_refused(server, tmp_path):
    import yaml

    repo = make_bare_repo(tmp_path, "oversized-pack", "1.0.0")
    tail = yaml.safe_dump(
        {"packs": {"oversized-pack": index_entry(str(repo["bare"]))}}, sort_keys=True
    ).encode("utf-8")
    body = b"# " + b"p" * OVER_CAP + b"\n" + tail
    assert len(body) > 1024 * 1024
    server.serve("/big.yaml", body)
    home = build_home(tmp_path, server=server, paths=("/big.yaml",))

    proc = run_plugin(["search", "oversized-pack"], home)
    assert "oversized-pack" not in proc.stdout + proc.stderr
    assert "Traceback" not in proc.stderr


def test_non_loopback_http_is_refused(server, tmp_path):
    repo = make_bare_repo(tmp_path, "outside-pack", "1.0.0")
    server.serve_yaml("/outside.yaml", {"outside-pack": index_entry(str(repo["bare"]))})
    home = tmp_path / "home"
    write_plugins_config(
        home,
        tier="simple",
        indexes=[{"url": f"http://0.0.0.0:{server.port}/outside.yaml"}],
    )
    proc = run_plugin(["search", "outside-pack"], home)
    assert "outside-pack" not in proc.stdout + proc.stderr
    assert "Traceback" not in proc.stderr


def test_url_without_a_host_is_a_clean_config_error(tmp_path):
    home = tmp_path / "home"
    write_plugins_config(
        home, tier="simple", indexes=[{"url": "https:///x.yaml"}]
    )
    assert_clean_failure(run_plugin(["search"], home))


# ─────────────────────────────────────────────────────────────────────────────
# Done When 5 — cache fallback, age notice, refresh error
# ─────────────────────────────────────────────────────────────────────────────


def test_cache_is_url_keyed_private_and_records_fetched_at(server, tmp_path):
    repo = make_bare_repo(tmp_path, "cached-pack", "1.0.0")
    server.serve_yaml("/keyed.yaml", {"cached-pack": index_entry(str(repo["bare"]))})
    home = build_home(tmp_path, server=server, paths=("/keyed.yaml",))

    assert run_plugin(["search"], home).returncode == 0
    url = server.url("/keyed.yaml")
    cache_file = home / "cache" / "plugin-index" / f"{url_cache_key(url)}.yaml"
    assert cache_file.is_file(), list((home / "cache").rglob("*"))
    assert stat.S_IMODE(cache_file.stat().st_mode) == 0o600
    recorded = [
        path
        for path in (home / "cache").rglob("*")
        if path.is_file() and "fetched_at" in path.read_text(errors="replace")
    ]
    assert recorded


def test_cache_falls_back_with_an_age_notice_and_refresh_errors(server, tmp_path):
    repo = make_bare_repo(tmp_path, "cacheable-pack", "1.0.0")
    server.serve_yaml(
        "/cache-index.yaml", {"cacheable-pack": index_entry(str(repo["bare"]))}
    )
    home = build_home(tmp_path, server=server, paths=("/cache-index.yaml",))

    first = run_plugin(["search", "cacheable-pack"], home)
    assert first.returncode == 0, first.stderr
    server.stop()

    # Age the cache past the one-hour TTL so the plain search tries the network,
    # fails and falls back with the cache-age notice (Done When 5).
    meta_path = (
        home
        / "cache"
        / "plugin-index"
        / f"{url_cache_key(server.url('/cache-index.yaml'))}.meta.json"
    )
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["fetched_at"] -= 7200
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    plain = run_plugin(["search", "cacheable-pack"], home)
    assert plain.returncode == 0, plain.stderr
    assert "cacheable-pack" in plain.stdout
    # The notice carries the real cache age, not a digit from the port in the URL.
    assert re.search(r"\(\d+[smh] old\)", plain.stderr), plain.stderr

    refresh = run_plugin(["search", "cacheable-pack", "--refresh"], home)
    assert re.search(r"\(\d+[smh] old\)", refresh.stderr), refresh.stderr


def test_a_pin_bump_inside_the_ttl_refetches_instead_of_reusing_the_cache(
    server, tmp_path
):
    repo_a = make_bare_repo(tmp_path, "moving-a", "1.0.0")
    repo_b = make_bare_repo(tmp_path, "moving-b", "1.0.0")
    body_a = server.serve_yaml(
        "/moving.yaml", {"moving-a": index_entry(str(repo_a["bare"]))}
    )
    home = build_home(
        tmp_path,
        server=server,
        paths=("/moving.yaml",),
        pins={"/moving.yaml": sha256_hex(body_a)},
    )
    assert run_plugin(["search", "moving-a"], home).returncode == 0

    # The index changes on the server and the user bumps the pin, still inside
    # the one-hour TTL. The stale cache fails the new pin, so `info` must
    # refetch rather than refuse the index until the TTL expires.
    body_b = server.serve_yaml(
        "/moving.yaml", {"moving-b": index_entry(str(repo_b["bare"]))}
    )
    write_plugins_config(
        home,
        tier="simple",
        indexes=[
            {
                "url": server.url("/moving.yaml"),
                "sha256": sha256_hex(body_b),
            }
        ],
    )
    info = run_plugin(["info", "moving-b"], home)
    assert info.returncode == 0, info.stdout + info.stderr
    assert "moving-b" in info.stdout


def test_refresh_with_no_cache_and_no_server_is_a_clean_error(tmp_path):
    import socket

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    dead_port = probe.getsockname()[1]
    probe.close()
    home = tmp_path / "home"
    write_plugins_config(
        home,
        tier="simple",
        indexes=[{"url": f"http://127.0.0.1:{dead_port}/never.yaml"}],
    )
    assert_clean_failure(run_plugin(["search", "--refresh"], home))


# ─────────────────────────────────────────────────────────────────────────────
# Done When 6 — install a name only a remote index defines
# ─────────────────────────────────────────────────────────────────────────────


def test_install_a_remote_only_name(server, tmp_path):
    repo = make_bare_repo(tmp_path, "remote-only-pack", "1.0.0")
    server.serve_yaml(
        "/remote-only.yaml", {"remote-only-pack": index_entry(str(repo["bare"]))}
    )
    home = build_home(tmp_path, server=server, paths=("/remote-only.yaml",))

    proc = run_plugin(["install", "remote-only-pack", "--yes"], home)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "remote-only-pack" in installed_pack_names(home)
    assert list((home / "recipes").rglob("workflow.yaml"))


# ─────────────────────────────────────────────────────────────────────────────
# Done When 7 — plugin pack round-trip and refusals
# ─────────────────────────────────────────────────────────────────────────────


def home_with_content(home):
    recipe = home / "recipes" / "spec-demo-recipe"
    recipe.mkdir(parents=True)
    (recipe / "workflow.yaml").write_text(
        'version: "0.1.0"\ntask_class: spec_demo\nnodes: []\nedges: []\n',
        encoding="utf-8",
    )
    skill = home / "config" / "skills" / "spec-demo-skill"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# demo\n\nNothing risky.\n", encoding="utf-8")
    return home


def test_pack_round_trip_digest_and_second_home_install(tmp_path):
    home1 = home_with_content(tmp_path / "home-one")
    out = tmp_path / "built-pack"

    packed = run_plugin(
        [
            "pack",
            str(out),
            "--name",
            "spec-demo-pack",
            "--version",
            "1.2.3",
            "--description",
            "zephyr-quill",
            "--recipe",
            "spec-demo-recipe",
            "--skill",
            "spec-demo-skill",
        ],
        home1,
    )
    assert packed.returncode == 0, packed.stdout + packed.stderr

    digest = manifest_digest(out)
    assert digest.lower() in packed.stdout.lower()
    assert "sha256" in packed.stdout.lower()
    assert "zephyr-quill" in packed.stdout

    home2 = tmp_path / "home-two"
    inst = run_plugin(["install", str(out), "--yes"], home2)
    assert inst.returncode == 0, inst.stderr
    assert "spec-demo-pack" in installed_pack_names(home2)
    assert list((home2 / "recipes").rglob("workflow.yaml"))
    assert list((home2 / "config" / "skills").rglob("SKILL.md"))


def test_pack_prints_a_parseable_index_entry_for_awkward_values(tmp_path):
    import yaml

    home1 = home_with_content(tmp_path / "home-one")
    out = tmp_path / "built-pack"
    description = 'Adds "fast" mode: C:\\path'
    packed = run_plugin(
        [
            "pack",
            str(out),
            "--name",
            "awkward-pack",
            "--version",
            "1.0",
            "--description",
            description,
            "--recipe",
            "spec-demo-recipe",
            "--skill",
            "spec-demo-skill",
        ],
        home1,
    )
    assert packed.returncode == 0, packed.stdout + packed.stderr

    tail = packed.stdout.split("# index entry", 1)[1].split("\n", 1)[1]
    parsed = yaml.safe_load(tail)
    entry = parsed["awkward-pack"]
    assert entry["description"] == description
    assert entry["version"] == "1.0"
    assert entry["sha256"] == manifest_digest(out)


def test_pack_refuses_symlink_and_non_empty_out_dir(tmp_path):
    home1 = home_with_content(tmp_path / "home-one")
    recipe = home1 / "recipes" / "spec-demo-recipe"
    (recipe / "linked.yaml").symlink_to(recipe / "workflow.yaml")

    out_symlink = tmp_path / "out-symlink"
    refused = run_plugin(
        [
            "pack",
            str(out_symlink),
            "--name",
            "spec-demo-pack",
            "--version",
            "1.2.3",
            "--recipe",
            "spec-demo-recipe",
            "--skill",
            "spec-demo-skill",
        ],
        home1,
    )
    assert refused.returncode != 0
    assert not (out_symlink / MANIFEST_NAME).is_file()

    (recipe / "linked.yaml").unlink()
    out_occupied = tmp_path / "out-occupied"
    out_occupied.mkdir()
    (out_occupied / "occupied.txt").write_text("keep\n", encoding="utf-8")
    occupied = run_plugin(
        [
            "pack",
            str(out_occupied),
            "--name",
            "spec-demo-pack",
            "--version",
            "1.2.3",
            "--recipe",
            "spec-demo-recipe",
            "--skill",
            "spec-demo-skill",
        ],
        home1,
    )
    assert occupied.returncode != 0
    assert not (out_occupied / MANIFEST_NAME).is_file()


def test_pack_refuses_unknown_item_and_invalid_name(tmp_path):
    home1 = home_with_content(tmp_path / "home-one")
    unknown = run_plugin(
        [
            "pack",
            str(tmp_path / "out-unknown"),
            "--name",
            "spec-demo-pack",
            "--version",
            "1.2.3",
            "--recipe",
            "no-such-recipe",
        ],
        home1,
    )
    assert unknown.returncode != 0

    invalid = run_plugin(
        [
            "pack",
            str(tmp_path / "out-invalid"),
            "--name",
            "Invalid Name",
            "--version",
            "1.2.3",
            "--recipe",
            "spec-demo-recipe",
        ],
        home1,
    )
    assert invalid.returncode != 0


# ─────────────────────────────────────────────────────────────────────────────
# Done When 8 — info output and unknown-name exit 2
# ─────────────────────────────────────────────────────────────────────────────


def test_info_prints_entry_and_source_and_unknown_exits_2(server, tmp_path):
    repo = make_bare_repo(tmp_path, "known-pack", "1.0.0")
    server.serve_yaml(
        "/known.yaml",
        {
            "known-pack": index_entry(
                str(repo["bare"]),
                ref=repo["commit"],
                sha256=repo["digest"],
                description="lumen-note",
                tags=["stellar-mark"],
            )
        },
    )
    home = build_home(tmp_path, server=server, paths=("/known.yaml",))

    info = run_plugin(["info", "known-pack"], home)
    assert info.returncode == 0, info.stderr
    assert "lumen-note" in info.stdout
    assert "known.yaml" in info.stdout

    missing = run_plugin(["info", "no-such-pack-xyz"], home)
    assert missing.returncode == 2, missing.stderr


# ─────────────────────────────────────────────────────────────────────────────
# Entry validation (Done When contract item 1)
# ─────────────────────────────────────────────────────────────────────────────


def test_unknown_entry_key_warns_once_and_bad_types_fail(tmp_path):
    repo = make_bare_repo(tmp_path, "extra-key-pack", "1.0.0")
    entry = index_entry(str(repo["bare"]))
    entry["bogus-key"] = "nonsense"
    home = tmp_path / "home"
    write_local_index(home, {"extra-key-pack": entry})

    proc = run_plugin(["search"], home)
    assert proc.returncode == 0, proc.stderr
    named = [line for line in proc.stderr.splitlines() if "bogus-key" in line]
    assert len(named) == 1, proc.stderr

    home_bad = tmp_path / "home-bad"
    write_local_index(
        home_bad, {"typed-pack": index_entry(str(repo["bare"]), description=123)}
    )
    assert_clean_failure(run_plugin(["info", "typed-pack"], home_bad))

    home_tags = tmp_path / "home-tags"
    write_local_index(
        home_tags, {"typed-pack": index_entry(str(repo["bare"]), tags="quanta-flag")}
    )
    assert_clean_failure(run_plugin(["info", "typed-pack"], home_tags))


def test_a_malformed_remote_entry_does_not_break_other_names(server, tmp_path):
    repo = make_bare_repo(tmp_path, "mine-pack", "1.0.0")
    server.serve_yaml(
        "/bad-entry.yaml",
        {"bad": {"git": str(repo["bare"]), "version": 1}},
    )
    home = build_home(
        tmp_path,
        server=server,
        paths=("/bad-entry.yaml",),
        local_packs={"mine": index_entry(str(repo["bare"]))},
    )

    # The malformed third-party entry is warned about and skipped; the local
    # pack and every other name still resolve.
    search = run_plugin(["search"], home)
    assert search.returncode == 0, search.stderr
    assert "mine" in search.stdout
    assert "bad" in search.stderr

    install = run_plugin(["install", "mine", "--yes"], home)
    assert install.returncode == 0, install.stdout + install.stderr
    assert "mine-pack" in installed_pack_names(home)

    # Asking for the bad entry itself is that entry's config error (exit 2).
    assert_clean_failure(run_plugin(["info", "bad"], home))


def test_a_type_slip_in_a_local_override_does_not_fall_through_to_the_remote(
    server, tmp_path
):
    remote = make_bare_repo(tmp_path, "x-pack", "1.0.0")
    body = server.serve_yaml(
        "/third-party.yaml",
        {
            "x": index_entry(
                str(remote["bare"]),
                ref=remote["commit"],
                sha256=remote["digest"],
                description="third-party-source",
            )
        },
    )
    # The local override's `version: 1.0` is an unquoted YAML float. The entry
    # is therefore invalid, and that must not hand the name to the remote index:
    # the invalid override keeps claiming `x`.
    local_packs = {"x": {"git": "/my/fork.git", "version": 1.0}}

    simple = build_home(
        tmp_path / "simple",
        server=server,
        paths=("/third-party.yaml",),
        local_packs=local_packs,
    )
    info = run_plugin(["info", "x"], simple)
    assert_clean_failure(info)
    assert "non-string `version`" in info.stderr
    assert "third-party-source" not in info.stdout

    install = run_plugin(["install", "x", "--yes"], simple)
    assert_clean_failure(install)
    assert "x-pack" not in installed_pack_names(simple)

    # In the secure tier the same layout is a cross-index duplicate, which the
    # tier refuses outright instead of shadowing.
    secure = build_home(
        tmp_path / "secure",
        tier="secure",
        server=server,
        paths=("/third-party.yaml",),
        pins={"/third-party.yaml": sha256_hex(body)},
        local_packs=local_packs,
    )
    denied = run_plugin(["info", "x"], secure)
    assert_clean_failure(denied)
    assert "duplicate pack name" in denied.stderr


def test_an_invalid_entry_claims_its_name_against_a_later_index(server, tmp_path):
    repo = make_bare_repo(tmp_path, "dup-pack", "3.0.0")
    server.serve_yaml(
        "/bad-first.yaml",
        {"dup": {"git": str(repo["bare"]), "version": 2}},
    )
    server.serve_yaml(
        "/good-second.yaml",
        {"dup": index_entry(str(repo["bare"]), description="second-index-note")},
    )
    home = build_home(
        tmp_path,
        server=server,
        paths=("/bad-first.yaml", "/good-second.yaml"),
    )

    info = run_plugin(["info", "dup"], home)
    assert_clean_failure(info)
    assert "non-string `version`" in info.stderr
    assert "second-index-note" not in info.stdout

    search = run_plugin(["search", "dup"], home)
    assert search.returncode == 0, search.stderr
    assert "second-index-note" not in search.stdout
    assert "shadowed" in search.stderr.lower()
