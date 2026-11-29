"""Kickoff item-12 checks for the deploy artifacts.

Server image, two-tier Compose and the Helm chart. Each kickoff clause is its
own test. Helm/docker probes are skipped when the CLI is not on PATH (item 12
conditions them on the binary being installed); the textual contract
assertions always run.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

import mini_ork.version

ROOT = Path(mini_ork.version.__file__).resolve().parent.parent

DOCKERFILE = ROOT / "docker" / "server" / "Dockerfile"
ENTRYPOINT = ROOT / "docker" / "server" / "entrypoint.sh"
DOCKERIGNORE = ROOT / "docker" / "server" / "Dockerfile.dockerignore"
COMPOSE_BASE = ROOT / "deploy" / "compose" / "docker-compose.yml"
COMPOSE_SECURE = ROOT / "deploy" / "compose" / "docker-compose.secure.yml"
CONFIG_DIR = ROOT / "deploy" / "compose" / "config"
CHART_DIR = ROOT / "deploy" / "helm" / "mini-ork"
CHART_YAML = CHART_DIR / "Chart.yaml"
VALUES_YAML = CHART_DIR / "values.yaml"
DEPLOYMENT_TPL = CHART_DIR / "templates" / "deployment.yaml"

HELM = shutil.which("helm")
DOCKER = shutil.which("docker")


def _text(path: Path) -> str:
    assert path.is_file(), f"missing in-scope file: {path.relative_to(ROOT)}"
    return path.read_text(encoding="utf-8")


def _yaml(path: Path):
    return yaml.safe_load(_text(path))


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items()
            if k not in ("OPENBAO_TOKEN", "OPENBAO_ROOT_TOKEN", "MINI_ORK_DOMAIN")}


def _docker_logical_lines(path: Path) -> list[str]:
    """Dockerfile lines with backslash continuations joined into one instruction.

    Comments and blank lines are dropped. Needed so a multi-line `ENV` (this
    Dockerfile already uses one) is checked as a whole instead of line by line.
    """
    logical: list[str] = []
    buf = ""
    for raw in _text(path).splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        if s.endswith("\\"):
            buf += s[:-1].rstrip() + " "
            continue
        buf += s
        logical.append(buf.strip())
        buf = ""
    if buf.strip():
        logical.append(buf.strip())
    return logical


def _docker_stages(path: Path) -> list[list[str]]:
    """Split the Dockerfile into stages, one list of lines per FROM."""
    stages: list[list[str]] = []
    current: list[str] = []
    for line in _text(path).splitlines():
        if re.match(r"\s*FROM\b", line, re.I):
            if current:
                stages.append(current)
            current = [line]
        elif current:
            current.append(line)
    if current:
        stages.append(current)
    return stages


def _compose_config(files: list[Path], env: dict[str, str]):
    cmd = [DOCKER, "compose"]
    for f in files:
        cmd += ["-f", str(f)]
    cmd += ["config"]
    return subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=str(ROOT))


def test_all_deploy_yaml_parses():
    """Kickoff item 12: 'every YAML parses'."""
    for path in (CHART_YAML, VALUES_YAML, COMPOSE_BASE, COMPOSE_SECURE):
        assert isinstance(_yaml(path), dict), f"{path.relative_to(ROOT)} must be a YAML mapping"
    for path in sorted(CONFIG_DIR.glob("*.yaml")):
        assert _yaml(path) is not None, f"{path.relative_to(ROOT)} must parse"


def test_dockerfile_runs_as_uid_10001():
    """Kickoff item 2: USER 10001, non-root miniork user, /data."""
    txt = _text(DOCKERFILE)
    users = re.findall(r"^USER\s+(\S+)", txt, re.M)
    assert users, "Dockerfile must set a non-root USER"
    assert users[-1] in ("10001", "miniork"), f"final USER must be 10001/miniork, got {users[-1]!r}"
    assert "10001" in txt, "uid 10001 must appear when creating the user"
    assert "/data" in txt, "/data must be created and owned by the runtime user"


def test_no_latest_image_tags():
    """Kickoff item 1 / Constraints: pin every image tag, no :latest."""
    for path in (DOCKERFILE, COMPOSE_BASE, COMPOSE_SECURE, VALUES_YAML):
        txt = _text(path)
        assert not re.search(r":latest(?![\w.\-])", txt), f"{path.relative_to(ROOT)} references :latest"
    # An untagged FROM is implicitly :latest, so require a tag or digest on
    # every FROM (and allow --platform= flags before the image reference).
    for line in _docker_logical_lines(DOCKERFILE):
        m = re.match(r"FROM\s+(?:--platform=\S+\s+)?(\S+)", line, re.I)
        if not m:
            continue
        ref = m.group(1)
        pinned = "@" in ref or ":" in ref.rsplit("/", 1)[-1]
        assert pinned, f"Dockerfile FROM {ref!r} has no explicit tag or digest"
    tag = str((_yaml(VALUES_YAML).get("image") or {}).get("tag") or "").strip()
    assert tag and tag != "latest", f"values.yaml image.tag must be a concrete tag, got {tag!r}"
    for path in (COMPOSE_BASE, COMPOSE_SECURE):
        cfg = _yaml(path)
        for name, svc in (cfg.get("services") or {}).items():
            image = svc.get("image") if isinstance(svc, dict) else None
            if image:
                assert re.search(r":[A-Za-z0-9][\w.\-]*$", str(image)), \
                    f"{path.relative_to(ROOT)} service {name}: unpinned image {image!r}"


def test_runtime_stage_never_copies_repo_config_directly():
    """Kickoff item 3: config/ enters the image only through the filtered builder.

    The build context is the repo root, whose config/ directory also holds
    gitignored, per-operator files (config/secrets.local.sh, *.local.*,
    rsi-cycle.yaml). A plain `COPY config ./config` in the runtime stage would
    bake those into a layer, so the builder must strip them and the runtime
    must copy from the builder, never from the context.
    """
    stages = _docker_stages(DOCKERFILE)
    assert len(stages) >= 2, "expected a builder and a runtime stage"
    runtime = "\n".join(stages[-1])
    for line in stages[-1]:
        s = line.strip()
        if not re.match(r"COPY\b", s, re.I):
            continue
        parts = shlex.split(s)
        if any(p.startswith("--from=") for p in parts):
            continue
        if any(p.rstrip("/") in ("config", "./config") for p in parts[1:]):
            raise AssertionError(f"runtime stage copies config/ from the context: {s!r}")
    assert re.search(r"COPY\s+--from=builder\s+/src/config\s+\./config", runtime), \
        "config/ must be copied from the builder's filtered tree"
    builder = "\n".join(stages[0])
    assert "rm -rf" in builder and "secrets.local" in builder, \
        "the builder must strip operator-local config before the runtime copies it"


def test_dockerfile_has_no_secret_env_or_arg_defaults():
    """Kickoff item 3: no secret/token/key in any ENV or ARG default.

    Backslash continuations are joined first, and EVERY NAME=value pair is
    checked (not just the first name on the line), plus the legacy
    `ENV NAME value` form — so `ENV A=1 OPENAI_API_KEY=...`, a continuation
    line, and `ENV OPENAI_API_KEY sk-...` are all caught.
    """
    secret_name = re.compile(r"KEY|TOKEN|SECRET|PASSWORD")

    def fail(name: str, value: str, line: str) -> None:
        raise AssertionError(f"{name} has a baked-in value ({value!r}) on: {line}")

    for line in _docker_logical_lines(DOCKERFILE):
        m = re.match(r"(ENV|ARG)\s+(.*)$", line)
        if not m:
            continue
        keyword, rest = m.group(1), m.group(2).strip()
        tokens = rest.split()
        if not tokens:
            continue
        if keyword == "ARG":
            for token in tokens:
                name, sep, value = token.partition("=")
                if sep and secret_name.search(name) and value.strip():
                    fail(name, value, line)
            continue
        if "=" in tokens[0]:
            for token in tokens:
                name, sep, value = token.partition("=")
                if sep and secret_name.search(name) and value.strip():
                    fail(name, value, line)
        else:
            # Legacy form: `ENV NAME value`, the rest of the line is the value.
            name, value = tokens[0], " ".join(tokens[1:]).strip()
            if secret_name.search(name) and value:
                fail(name, value, line)


def test_base_compose_loopback_only():
    """Kickoff item 7: the port is bound to 127.0.0.1 only."""
    svc = _yaml(COMPOSE_BASE)["services"]["mini-ork"]
    ports = svc.get("ports") or []
    assert ports, "base tier must publish the port"
    for p in ports:
        s = str(p)
        assert s.startswith("127.0.0.1:") or (isinstance(p, dict) and p.get("host_ip") == "127.0.0.1"), \
            f"base port {s!r} must bind 127.0.0.1 only"
        assert "0.0.0.0" not in s, f"base port {s!r} must not bind all interfaces"


def test_secure_overlay_no_mini_ork_host_port_and_fails_closed():
    """Kickoff item 8: no host port for mini-ork; ${OPENBAO_TOKEN:?} fails up."""
    overlay = _yaml(COMPOSE_SECURE)
    mini = overlay["services"]["mini-ork"]
    assert "ports" not in mini, "the overlay must add no host ports for mini-ork"
    # Only mini-ork's own entry matters: the openbao service's line is not a
    # guard on mini-ork's token.
    token = (mini.get("environment") or {}).get("OPENBAO_TOKEN")
    assert isinstance(token, str) and token.startswith("${OPENBAO_TOKEN:?"), \
        f"mini-ork OPENBAO_TOKEN must be the required form ${{OPENBAO_TOKEN:?...}}, got {token!r}"
    # The bundled dev OpenBao must never receive mini-ork's scoped token: dev
    # mode mints its own root token and prints it for the one-time setup steps.
    openbao_env = (overlay["services"].get("openbao") or {}).get("environment") or {}
    assert "OPENBAO_TOKEN" not in str(openbao_env.get("BAO_DEV_ROOT_TOKEN_ID", "")), \
        "the openbao service must not reuse mini-ork's scoped token as its root token"
    ro = [m for m in mini.get("volumes") or [] if isinstance(m, dict)]
    assert any(str(m.get("target", "")).endswith("/data/.mini-ork/config-mount")
               and m.get("read_only") is True for m in ro), \
        "config/ must mount read-only at /data/.mini-ork/config-mount"


@pytest.mark.skipif(not DOCKER, reason="docker CLI not installed")
def test_compose_config_validates_and_overlay_fails_closed():
    """Kickoff item 7/8: compose config validates; overlay fails without token."""
    base = _compose_config([COMPOSE_BASE], _clean_env())
    assert base.returncode == 0, f"base compose config failed: {base.stderr}"
    merged = yaml.safe_load(base.stdout)
    for p in merged["services"]["mini-ork"].get("ports") or []:
        assert p.get("host_ip") == "127.0.0.1", f"resolved port must stay loopback, got {p!r}"
    # Done When 4: exactly these two variables are enough to configure the
    # overlay — the dev root token is minted inside the container, not here.
    env = _clean_env()
    env["MINI_ORK_DOMAIN"] = "example.invalid"
    env["OPENBAO_TOKEN"] = "placeholder-not-a-secret"
    good = _compose_config([COMPOSE_BASE, COMPOSE_SECURE], env)
    assert good.returncode == 0, f"overlay config failed with vars set: {good.stderr}"
    # Set the domain but leave only OPENBAO_TOKEN unset, so a failure proves
    # the token guard rather than the domain guard.
    no_token = _clean_env()
    no_token["MINI_ORK_DOMAIN"] = "example.invalid"
    failed = _compose_config([COMPOSE_BASE, COMPOSE_SECURE], no_token)
    assert failed.returncode != 0, "overlay must FAIL to configure when OPENBAO_TOKEN is unset"
    assert "OPENBAO_TOKEN" in failed.stderr, \
        f"the failure must name OPENBAO_TOKEN, got: {failed.stderr}"


@pytest.mark.skipif(not HELM, reason="helm not installed")
def test_helm_lint_passes():
    """Kickoff item 12 / Done When 3: helm lint exits 0."""
    proc = subprocess.run([HELM, "lint", str(CHART_DIR)], capture_output=True, text=True, cwd=str(ROOT))
    assert proc.returncode == 0, f"helm lint failed:\n{proc.stdout}{proc.stderr}"


def _helm_render(extra=()):
    proc = subprocess.run([HELM, "template", "rel", str(CHART_DIR), *extra],
                          capture_output=True, text=True, cwd=str(ROOT))
    assert proc.returncode == 0, f"helm template failed:\n{proc.stderr}"
    return [d for d in yaml.safe_load_all(proc.stdout) if isinstance(d, dict)]


@pytest.mark.skipif(not HELM, reason="helm not installed")
def test_helm_template_renders_secure_defaults():
    """Kickoff item 10/12: replicas 1, non-root, read-only rootfs, no Secret."""
    docs = _helm_render()
    kinds = {d.get("kind") for d in docs}
    assert "Secret" not in kinds, "the chart must never render a Secret"
    deps = [d for d in docs if d.get("kind") == "Deployment"]
    assert len(deps) == 1, "exactly one Deployment must render"
    dep = deps[0]
    assert dep["spec"]["replicas"] == 1
    assert dep["spec"]["strategy"]["type"] == "Recreate"
    pod = dep["spec"]["template"]["spec"]
    scopes = [pod.get("securityContext") or {}]
    scopes += [c.get("securityContext") or {} for c in pod.get("containers") or []]
    flat: dict = {}
    for sc in scopes:
        flat.update(sc)
    assert flat.get("runAsNonRoot") is True
    assert flat.get("readOnlyRootFilesystem") is True
    assert flat.get("runAsUser") == 10001
    assert flat.get("allowPrivilegeEscalation") is False


@pytest.mark.skipif(not HELM, reason="helm not installed")
def test_helm_ingress_only_when_enabled():
    """Kickoff item 9/12: Ingress renders only with ingress.enabled=true."""
    assert "Ingress" not in {d.get("kind") for d in _helm_render()}
    assert "Ingress" in {d.get("kind") for d in _helm_render(["--set", "ingress.enabled=true"])}


def test_entrypoint_is_posix_sh():
    """Kickoff items 4/12: #!/bin/sh, set -eu, init + exec serve."""
    txt = _text(ENTRYPOINT)
    assert txt.splitlines()[0].strip() == "#!/bin/sh"
    assert re.search(r"^set -eu$", txt, re.M)
    assert "state.db" in txt and "mini-ork init" in txt
    assert re.search(r"^exec\s+mini-ork\s+serve\b", txt, re.M)
    proc = subprocess.run(["/bin/sh", "-n", str(ENTRYPOINT)], capture_output=True, text=True)
    assert proc.returncode == 0, f"sh -n failed: {proc.stderr}"


def test_entrypoint_config_sync_is_guarded():
    """Kickoff item 8: sync never clobbers an operator edit unless overwrite."""
    txt = _text(ENTRYPOINT)
    assert "config-mount" in txt and "MINI_ORK_CONFIG_SYNC" in txt
    assert "overwrite" in txt
    assert re.search(r"\[\s*!\s*-", txt), "the copy must be guarded by an existence test"


def test_dockerignore_excludes_build_context():
    """Kickoff item 6: the build context excludes runtime/state dirs."""
    txt = _text(DOCKERIGNORE)
    for entry in (".git", ".mini-ork", "runs/", ".venv", "**/__pycache__", "scratchpad/", "tmp/"):
        assert entry in txt, f".dockerignore must exclude {entry}"
