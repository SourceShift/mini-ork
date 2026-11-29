# syntax=docker/dockerfile:1.7
#
# mini-ork server image — one shared `mini-ork serve` for a team.
#
# Two stages: the builder installs the engine plus the `web` extra
# (fastapi + uvicorn) into a virtualenv, and the runtime carries that venv plus
# the engine tree (recipes/, db/, config/). Build from the repo root:
#
#   docker build -f docker/server/Dockerfile -t mini-ork/server:0.10.0 .
#
# Nothing secret is baked into a layer: provider keys come from the vault chain
# at runtime, and the secure Compose/Helm tiers inject OPENBAO_TOKEN from the
# environment.

FROM python:3.12-slim AS builder

# Install into a venv so the runtime stage can copy a self-contained tree and
# the `mini-ork` launcher can re-exec into it (MINI_ORK_VENV below).
ENV VIRTUAL_ENV=/opt/venv
RUN python -m venv "$VIRTUAL_ENV"
ENV PATH="$VIRTUAL_ENV/bin:$PATH"

WORKDIR /src

# Only what setuptools needs to build the wheel. The engine tree itself is
# copied into the runtime image so `mini-ork init` finds recipes/, db/
# migrations and config/ under a stable root.
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY mini_ork ./mini_ork

# config/ is staged HERE, not copied straight from the build context into the
# runtime stage: the repository's config/ directory also holds gitignored,
# per-operator files (config/secrets.local.sh and friends), and the context is
# the repo root, so a plain `COPY config` would bake provider keys into an
# image layer. Strip every local/secret shape in this stage and the runtime
# only ever copies the filtered tree.
COPY config ./config
RUN rm -rf \
        config/secrets.local.sh \
        config/local.sh \
        config/rsi-cycle.yaml \
        config/.agents.effective.yaml \
 && find config -maxdepth 1 \( -name '*.local.*' -o -name '*secrets.local*' \) -exec rm -rf {} +

RUN pip install --no-cache-dir ".[web]"


FROM python:3.12-slim

# git: recipes fetch and patch working trees. sqlite3: the run store and
# backups. curl: the HEALTHCHECK below.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl git sqlite3 \
 && rm -rf /var/lib/apt/lists/*

# Non-root runtime identity. uid 10001 is stable across the Compose and Helm
# tiers (runAsUser: 10001), so the /data volume keeps one owner everywhere.
RUN groupadd --gid 10001 miniork \
 && useradd --uid 10001 --gid miniork --create-home --home-dir /home/miniork --shell /usr/sbin/nologin miniork

COPY --from=builder /opt/venv /opt/venv

# The engine tree. The launcher resolves MINI_ORK_ROOT to this directory and
# `mini-ork init` reads recipes/, db/ and config/ from here.
WORKDIR /opt/mini-ork
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY mini_ork ./mini_ork
COPY bin ./bin
# Filtered in the builder stage (see the `RUN rm -rf` above), never straight
# from the build context — that path can carry operator-local secrets.
COPY --from=builder /src/config ./config
COPY db ./db
COPY examples ./examples
COPY recipes ./recipes
COPY schemas ./schemas
COPY skills ./skills
COPY prompts ./prompts
COPY docker/server/entrypoint.sh /usr/local/bin/mini-ork-entrypoint

RUN chmod +x /opt/mini-ork/bin/mini-ork /usr/local/bin/mini-ork-entrypoint \
 && ln -s /opt/mini-ork/bin/mini-ork /usr/local/bin/mini-ork \
 && mkdir -p /data/.mini-ork/config /data/.mini-ork/config-mount \
 && chown -R 10001:10001 /data

ENV MINI_ORK_HOME=/data/.mini-ork \
    MINI_ORK_ROOT=/opt/mini-ork \
    MINI_ORK_VENV=/opt/venv \
    PATH="/opt/venv/bin:/opt/mini-ork/bin:/usr/local/bin:$PATH"

# All engine state (SQLite + config) lives under /data so the container
# filesystem can be mounted read-only by the Helm chart.
WORKDIR /data

USER 10001

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD curl -fsS "http://127.0.0.1:${MINI_ORK_PORT:-7090}/health" || exit 1

ENTRYPOINT ["/usr/local/bin/mini-ork-entrypoint"]
CMD ["serve"]
