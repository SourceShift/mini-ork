# Publishing the Python package to PyPI

`mini-ork` is set up to ship to PyPI on every `v*` tag, but the publisher is not
registered yet: no version is on PyPI, and releases carry the wheel instead. When the
first one is published, change the install commands in `README.md` and
`docs/PYTHON-SDK.md`, and the test that expects a wheel link in both
(`test_the_docs_install_the_wheel_of_this_version`).
Two paths exist, and one config (a repository tag) selects between them:

| Tier | Who it is for | Credential | Where it runs |
|---|---|---|---|
| **Trusted Publishing** (recommended) | real and shared use, CI | short-lived OIDC token, nothing stored | `.github/workflows/release.yml` job `publish-pypi` |
| **Token** (simple) | a laptop, a one-off release | `pypi-…` API token, pasted at the prompt | `uv publish --token …` |

Both publish the same artifacts; neither path can push a build that the full CI
matrix did not accept, because `release.yml` calls `ci.yml` as its first job.

## What the distribution contains

The wheel carries **code and its runtime data — not a runner**:

- the primitive modules (`Crucible`, `dispatch_model`, `memory`, `router`),
- the typed spec objects and the extension registries,
- the two tracked non-Python files the code opens at runtime —
  `mini_ork/acp_orchestrator/prompt.md` and
  `mini_ork/gates/probes/artifact_contract_probes.json`,
- one entry point: `mini-ork-python` (a smoke check).

It does **not** carry `recipes/`, `schemas/`, `config/`, `bin/mini-ork` or the
installer. Those live in the checkout, so the `MiniOrk` orchestrator needs
`root=` (or `MINI_ORK_ROOT`) pointing at one and raises `MiniOrkError` on first
use when the launcher is absent. See [docs/PYTHON-SDK.md](../PYTHON-SDK.md).

The SPA bundle under `mini_ork/web/static/` is **not** shipped either: it is a
gitignored build artifact of `ui/`, so a clean checkout — including the CI
runner — does not have one. Shipping it when a developer happens to have built
it would make two builds of the same tag differ. A PyPI install therefore has
no web UI; `mini-ork serve` from the checkout serves it as usual.

Package data regresses silently. `[tool.setuptools.package-data]` lists the two
files above, and the `release` job fails the tag when the built wheel does not
contain them.

The version comes from exactly one file, `mini_ork/version.py`. `pyproject.toml`
declares `dynamic = ["version"]`, and `release.yml` refuses a tag whose name does
not match that string — a tag is a label, not a version bump.

## Trusted Publishing setup (one time)

1. On PyPI: **Account → Publishing → Add a pending publisher**.
   (Until this exists, the `publish-pypi` job is **skipped**, not failed: it
   is gated on the repository variable `PYPI_PUBLISH`. Flip it once the
   publisher is registered: `gh variable set PYPI_PUBLISH --body true --repo
   SourceShift/mini-ork`. A release without it is still a complete GitHub
   release with the wheel attached.)
2. Fill in exactly:
   - PyPI Project Name: `mini-ork`
   - Owner: `SourceShift`
   - Repository name: `mini-ork`
   - Workflow name: `release.yml`
   - Environment name: `pypi`
3. In the GitHub repository: **Settings → Environments → `pypi`**. Add required
   reviewers if a release should not be publishable without a person.

The environment name is part of the trust boundary: PyPI checks it against the
`environment:` key in the job. Renaming either side breaks the exchange with
`invalid-publisher`.

## Release flow

```bash
# 1. bump the single source of truth
$EDITOR mini_ork/version.py          # __version__ = "X.Y.Z"

# 2. pre-flight, before the tag exists
uv build
unzip -l dist/mini_ork-X.Y.Z-py3-none-any.whl | grep -E 'prompt\.md|probes/'
python3 -m venv /tmp/mo-wheel && /tmp/mo-wheel/bin/pip install dist/*.whl
cd /tmp && /tmp/mo-wheel/bin/python -c "import mini_ork; print(mini_ork.__file__)"
cd /tmp && /tmp/mo-wheel/bin/mini-ork-python                        # {"ok": true, ...}

# 3. tag — this is the publish trigger
git tag vX.Y.Z && git push origin vX.Y.Z
```

The tag runs, in order: full CI (`verify`) → build + GitHub release (`release`,
which also verifies the wheel's version **and** that its package data is present)
→ upload of that exact `dist/` to PyPI (`publish-pypi`).

Run the pre-flight from outside the repository. Python puts the current
directory first on `sys.path`, so `python -c "import mini_ork"` inside the
checkout imports the source tree and proves nothing about the wheel.

## Token path (no CI, no OIDC)

```bash
uv build
read -rs UV_PUBLISH_TOKEN && export UV_PUBLISH_TOKEN   # paste the token; it is not echoed
uv publish                                             # reads the variable
unset UV_PUBLISH_TOKEN
```

`pyproject.toml` is not involved. Use a token scoped to the project (not an
account-wide token) and revoke it after the release; `~/.pypirc` and any
`PYPI_*`/`TWINE_*` variable are credential material — never commit, never log.

Do not use `--token`: argv is visible in process listings and shell history.

## Failure modes

| Symptom | Cause | Fix |
|---|---|---|
| `File already exists` | the version is already on PyPI, and PyPI cannot replace a file | bump `mini_ork/version.py`, re-tag with the new number |
| `invalid-publisher` | workflow name, repo, or environment differs from the pending publisher | correct the PyPI publisher; do not add a token secret to paper over it |
| `publish` step waits indefinitely | the `pypi` environment has required reviewers | a reviewer approves the deployment |
| wheel installs, `mini_ork.web` crashes on a missing `static/` | package data regressed | the `release` job's artifact check should have failed first; fix `[tool.setuptools.package-data]` |
| `twine check` fails on the description | README links to a file that is not in the sdist | keep README links pointing at paths shipped in `dist/*.tar.gz` |

## After a release

```bash
pip index versions mini-ork                 # the new version is resolvable
python3 -m venv /tmp/mo-check && /tmp/mo-check/bin/pip install 'mini-ork==X.Y.Z'
```

Then confirm the PyPI page renders the README, the project links resolve to
`https://miniork.dev/` and `https://docs.miniork.dev/`, and the wheel's
`Requires-Python` is `>=3.11`.
