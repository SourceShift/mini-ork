# Deploy `mini-ork serve` for a team

Two supported ways to self-host the API for more than one person:

- **Simple tier** — Docker Compose on a laptop or a single box, reachable only
  on loopback.
- **Secure tier** — the same Compose project with a TLS front (Caddy) and an
  OpenBao vault, or the Helm chart on Kubernetes.

Both run the same `mini-ork serve`. State lives in a SQLite file,
`$MINI_ORK_HOME/state.db`, on a persistent volume.

## Simple tier

For one box, no domain, no TLS:

```bash
git clone <mini-ork repo> && cd mini-ork
docker compose -f deploy/compose/docker-compose.yml up -d --build
curl http://127.0.0.1:7090/health
```

A pre-built image is published on every tagged release as
`ghcr.io/sourceshift/mini-ork:<version>` (also `:<major.minor>` and `:latest`),
built from the same `docker/server/Dockerfile` by `.github/workflows/release.yml`.
Point `image:` at it to skip the local build.

The published port is `127.0.0.1:7090:7090` — bound to **loopback only**, so
nothing off-host can reach the API. The server boots itself: on first start the
entrypoint runs `mini-ork init` when `state.db` is missing, then `exec`s
`mini-ork serve --host 0.0.0.0 --port 7090`. All state is in the named volume
`mini-ork-home`, mounted at `/data`.

Copy `deploy/compose/.env.example` to `deploy/compose/.env` for non-secret
knobs only. Provider keys never go in `.env`; register them inside the running
container:

```bash
docker compose -f deploy/compose/docker-compose.yml exec mini-ork \
  mini-ork providers configure
```

Stop, without losing data: `docker compose ... down`. Delete everything:
`docker compose ... down -v`.

## Secure tier (Compose)

Adds a Caddy TLS terminator and an OpenBao vault. **Two different OpenBao
credentials are involved, and they are not interchangeable:**

| Variable | Who holds it | What it is |
| --- | --- | --- |
| `OPENBAO_ROOT_TOKEN` | setup steps only | the bundled dev server's root token (printed in its logs at start) |
| `OPENBAO_TOKEN` | the mini-ork container | a short-lived, path-scoped token |

mini-ork never holds the root token. `deploy/compose/config/vault.yaml` reads
only `OPENBAO_TOKEN` and is scoped to the two `secret/data/mini-ork/<role>`
paths, so a bug in mini-ork cannot read the whole vault.

The bundled `openbao` service runs `server -dev`, which is **in-memory**: it
persists nothing, so restarting it wipes the pepper and every provider key and
invalidates all minted API keys. It is there to try the secure tier out, not to
run it. For production, point `address:` in
`deploy/compose/config/vault.yaml` at a real persistent OpenBao and remove the
`openbao` service from the overlay.

### 1. Boot OpenBao and seed it

```bash
export MINI_ORK_DOMAIN=ork.example.com
# Placeholder so Compose can interpolate the file; replaced below.
export OPENBAO_TOKEN=unset

docker compose -f deploy/compose/docker-compose.yml \
               -f deploy/compose/docker-compose.secure.yml up -d openbao

# Dev mode mints its own random root token and prints it once at start. Capture
# it for the setup steps only — it is never handed to mini-ork.
export OPENBAO_ROOT_TOKEN="$(
  docker compose -f deploy/compose/docker-compose.yml \
                 -f deploy/compose/docker-compose.secure.yml \
                 logs openbao | sed -n 's/^.*Root Token: //p' | tail -n 1
)"
test -n "$OPENBAO_ROOT_TOKEN" || { echo "root token not found in openbao logs" >&2; exit 1; }
```

Generate the API-key pepper **inside** the OpenBao container (so it never
reaches shell history), write it to both role paths, write a read-only policy
over exactly those paths, and mint the scoped token:

```bash
export OPENBAO_TOKEN="$(
  docker compose -f deploy/compose/docker-compose.yml \
                 -f deploy/compose/docker-compose.secure.yml \
                 exec -T \
                 -e BAO_TOKEN="$OPENBAO_ROOT_TOKEN" \
                 -e VAULT_TOKEN="$OPENBAO_ROOT_TOKEN" \
                 openbao sh -ec '
    pepper=$(od -An -N32 -tx1 /dev/urandom | tr -d " \n")
    for role in collector reviewer; do
      bao kv put "secret/mini-ork/$role" MO_APIKEY_PEPPER="$pepper" >/dev/null
    done
    printf "%s\n" \
      "path \"secret/data/mini-ork/collector\" { capabilities = [\"read\"] }" \
      "path \"secret/metadata/mini-ork/collector\" { capabilities = [\"read\"] }" \
      "path \"secret/data/mini-ork/reviewer\" { capabilities = [\"read\"] }" \
      "path \"secret/metadata/mini-ork/reviewer\" { capabilities = [\"read\"] }" \
      | bao policy write mini-ork - >/dev/null
    bao token create -policy=mini-ork -ttl=24h -field=token
  '
)"
```

This is required before minting API keys: with `apikeys.yaml` at `tier: secure`,
`mini-ork apikeys create` fails closed if `MO_APIKEY_PEPPER` does not resolve
from the vault (that is the fail-closed the tier exists for). Re-run the seeding
step after an OpenBao restart — dev mode forgets it.

### 2. Start the stack and mint keys

```bash
docker compose -f deploy/compose/docker-compose.yml \
               -f deploy/compose/docker-compose.secure.yml up -d --build
```

- Caddy terminates TLS for `$MINI_ORK_DOMAIN` (ACME by default) and
  reverse-proxies to `mini-ork:7090` using `deploy/compose/Caddyfile`.
- `MINI_ORK_DOMAIN` and `OPENBAO_TOKEN` use Compose's required-variable form,
  so a missing value fails the `up` instead of starting in a half-configured
  state. The dev server's root token is minted inside the container, not a
  Compose variable, so the overlay stays configurable with just those two.
- The mini-ork container publishes no additional host port; the TLS front is
  Caddy. (Compose cannot drop the base tier's loopback port, and it stays
  `127.0.0.1`-bound, so it is not reachable off-host.)
- `deploy/compose/config/` is mounted read-only at
  `/data/.mini-ork/config-mount`. On start the entrypoint copies new files into
  `/data/.mini-ork/config/` but **never overwrites** a file the operator edited
  inside the volume unless `MINI_ORK_CONFIG_SYNC=overwrite` is set.
- `config/team.yaml` enables team mode at `tier: secure`, `config/apikeys.yaml`
  carries `tier: secure`, and `config/vault.yaml` points the vault chain at
  OpenBao.

Confirm the posture, then mint a role-scoped key for each person (the key
prints exactly once):

```bash
docker compose exec mini-ork mini-ork apikeys tier
docker compose exec mini-ork mini-ork apikeys create --role admin --label alice
docker compose exec mini-ork mini-ork apikeys create --role reviewer --label bob
```

### Using an external OpenBao

`OPENBAO_ADDR` is **not** read by the vault backend: `vault.yaml`'s `address:`
is the only source. Edit that value, remove the bundled `openbao` service, and
if `/data/.mini-ork/config/vault.yaml` already exists in the volume, start with
`MINI_ORK_CONFIG_SYNC=overwrite` so the mounted config replaces the old copy.

## Helm

The chart lives at `deploy/helm/mini-ork`. Its defaults are the **secure
posture**: team mode on at `tier: secure`, and the vault resolved through
OpenBao. One replica, `strategy: Recreate`, a PVC at `/data`, a ConfigMap at
`/data/.mini-ork/config-mount`, probes on `/health`, and a locked-down pod
(`runAsNonRoot`, `runAsUser: 10001`, `readOnlyRootFilesystem: true`, all
capabilities dropped, only `/tmp` writable).

**The chart never creates a Secret.** Create one out of band and pass its name:

```bash
kubectl -n mini-ork create secret generic mini-ork-secrets \
  --from-literal=OPENBAO_TOKEN=<scoped-token>

helm install mini-ork deploy/helm/mini-ork \
  --namespace mini-ork --create-namespace \
  --set existingSecret=mini-ork-secrets \
  --set image.repository=registry.example.com/mini-ork/server \
  --set image.tag=0.11.0
```

The Secret is consumed only through `envFrom.secretRef`. It must carry
`OPENBAO_TOKEN` — the short-lived, path-scoped token, never the OpenBao root
token. `MO_APIKEY_PEPPER` must already exist in your OpenBao under
`secret/mini-ork/<role>` before minting API keys; seed it the same way as in
the Compose secure tier (generate it inside the vault, never in your shell).

The ConfigMap is copied into the PVC on first start, and the entrypoint
**keeps** a file that already exists there. So a later
`helm upgrade --set team.config=...` (or a changed `vault.address`) reaches the
ConfigMap but not the running volume unless you tell it to overwrite:

```bash
helm upgrade mini-ork deploy/helm/mini-ork \
  --reuse-values --set configSync=overwrite
```

`configSync: overwrite` makes the mounted config win on every start; set it
back to `""` afterwards if you want in-volume edits preserved again.

Ingress is off by default; a TLS block is ready in `values.yaml`, and enabling
it is:

```bash
helm upgrade mini-ork deploy/helm/mini-ork \
  --set ingress.enabled=true \
  --set ingress.hosts[0].host=ork.example.com \
  --set ingress.tls[0].secretName=mini-ork-tls
```

Reach the API during rollout with
`kubectl -n mini-ork port-forward svc/mini-ork 7090:7090`.

## Backups

The server writes SQLite in WAL mode, so `state.db` alone can miss the newest
committed transactions. Either copy the database **together with its `-wal`
sidecar** (`state.db-wal`, and `state.db-shm` if present) while the server is
stopped, or let SQLite produce a consistent snapshot from inside the container:

```bash
docker compose exec mini-ork \
  sqlite3 /data/.mini-ork/state.db ".backup /data/backup.db"
docker compose cp mini-ork:/data/backup.db ./backup.db
```

With Helm, run the same `.backup` against the PVC (for example from an
`kubectl exec` into the pod) and copy the result out. Restore by stopping the
server, replacing `state.db` (and removing stale `-wal`/`-shm` files), and
starting it again.

## Why one replica

There is exactly one replica because the run store is **SQLite**, which has a
**single writer** on a single filesystem. Postgres is not the run store. Two
replicas would either corrupt the database or split runs across two stores, so
the Deployment uses `strategy: Recreate` and `replicas: 1`; scaling out requires
a different storage backend, not a larger replica count.
