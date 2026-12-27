# Production secrets and first-start checklist

## Purpose

This owner-run checklist documents the controlled bootstrap procedure for the
Python API without committing, printing, or copying real production secrets
into Git.

Current production reference:

- provider: Timeweb Cloud;
- public IPv4: `147.45.154.166`;
- repository: `timafor-code/sredi-svoih-app`;
- host workspace: `/opt/sredi-svoih-app`;
- public API hostname: `api.sredisvoihapp.ru`;
- public Admin hostname: `admin.sredisvoihapp.ru`;
- public registration hostname: `reg.sredisvoihapp.ru`;
- host Nginx terminates public HTTPS and proxies FastAPI through
  `127.0.0.1:8000`;
- PostgreSQL has no published host port.

**Existing production is already initialized. Do not rerun the secret-generation
or env-file creation steps below against the live host merely because this
runbook is being followed.** Those sections are bootstrap/reference material.
For an existing deployment, preserve the current owner-managed secrets and
change them only through an explicit reviewed rotation/recovery operation.

Optional service state such as email, object storage, push, and privacy workers
is managed separately. This bootstrap checklist is not the source of truth for
whether those services are currently enabled.

Section 12 describes the fail-closed production configuration validation that
applies to every production start. It does not require recreating either env
file or rotating any credential.

## Non-negotiable secret boundary

Real production values live only in these owner-managed server files:

```text
infra/env/.env.compose.production
infra/env/.env.api.production
infra/env/.env.migrator.production
infra/env/.env.worker.production
```

Each service owns its own file, and each file carries only that service's
database credential. The API runtime file never carries the bootstrap or the
migrator credential, the migrator file never carries the runtime credential,
and the worker file never carries either of them.

They must:

- remain ignored by Git;
- be owned by the deployment account;
- use mode `0600`;
- never be pasted into issues, PRs, chat, screenshots, shell commands, logs, or
  client environment files;
- never be copied into a Docker image layer.

The committed files below are examples only and contain fake placeholders:

```text
infra/env/compose.prod.env.example
infra/env/api.prod.env.example
infra/env/migrator.prod.env.example
infra/env/worker.prod.env.example
```

## 1. Sync the approved production commit

Run on the server as `deploy` after the relevant PR has been merged:

```bash
cd /opt/sredi-svoih-app
git status --short
git fetch origin
git switch main
git pull --ff-only origin main
git status --short
git rev-parse HEAD
```

Stop if tracked files are modified, deleted, staged, conflicted, or otherwise
unexpected. Do not discard server changes merely to make the checkout clean.

## 2. Verify the secret files are ignored before creating them

```bash
cd /opt/sredi-svoih-app
git check-ignore -v \
  infra/env/.env.compose.production \
  infra/env/.env.api.production \
  infra/env/.env.migrator.production \
  infra/env/.env.worker.production
```

All four paths must be reported as ignored. Do not create real secret files
until this check succeeds.

## 3. Generate independent bootstrap secrets without printing them

Use URL-safe hexadecimal values so the PostgreSQL password can be embedded in
the SQLAlchemy URL without extra escaping.

```bash
cd /opt/sredi-svoih-app
umask 077
POSTGRES_PASSWORD="$(openssl rand -hex 32)"
API_JWT_SECRET="$(openssl rand -hex 32)"
API_TOKEN_HASH_SECRET="$(openssl rand -hex 32)"
API_MIGRATOR_DB_PASSWORD="$(openssl rand -hex 32)"
API_RUNTIME_DB_PASSWORD="$(openssl rand -hex 32)"
API_ERASURE_DB_PASSWORD="$(openssl rand -hex 32)"
API_BACKUP_DB_PASSWORD="$(openssl rand -hex 32)"
GIT_SHA="$(git rev-parse HEAD)"
```

Requirements:

- every generated value above must be independently generated; the four
  database role passwords are four different values and none of them may
  reuse `POSTGRES_PASSWORD` or any application secret;
- never reuse one value for another purpose;
- do not run `echo`, `printf`, `env`, `set`, or another command that prints the
  values;
- if the shell session is interrupted before the files are written, generate a
  new set rather than trying to recover the old values.

## 4. Create the Compose production environment file

```bash
cd /opt/sredi-svoih-app
cat > infra/env/.env.compose.production <<EOF
SREDI_API_IMAGE=sredi-svoih-api:${GIT_SHA}
API_ENV_FILE=./env/.env.api.production
MIGRATE_ENV_FILE=./env/.env.migrator.production
PRIVACY_WORKER_ENV_FILE=./env/.env.worker.production
POSTGRES_DB=sredi_api
POSTGRES_USER=sredi_api
POSTGRES_PASSWORD=${POSTGRES_PASSWORD}
API_MIGRATOR_DB_PASSWORD=${API_MIGRATOR_DB_PASSWORD}
API_RUNTIME_DB_PASSWORD=${API_RUNTIME_DB_PASSWORD}
API_ERASURE_DB_PASSWORD=${API_ERASURE_DB_PASSWORD}
API_BACKUP_DB_PASSWORD=${API_BACKUP_DB_PASSWORD}
EOF
chmod 600 infra/env/.env.compose.production
```

`POSTGRES_USER` and `POSTGRES_PASSWORD` are the administrative database
role. They are used by the one-shot `bootstrap` profile only and are never
injected into the API runtime, the migrator or the privacy-erasure worker.

The four role passwords are used by the one-shot bootstrap step to create the
migrator, runtime, erasure-worker and backup roles. The same values appear
inside the matching `API_DB_DSN` or `DATABASE_URL` of the owner-managed
service files, so each role password appears in exactly two owner-managed
files. No service file contains the password of another role.

## 5. Create the API, migrator and privacy-erasure worker environment files

The first controlled start keeps optional external dependencies disabled. The
`.invalid` public/client URLs below are deliberate bootstrap placeholders: they
allow the API process to start without accidentally authorizing an unreviewed
browser origin. Do not cut over admin, public web, or mobile clients while
these placeholders remain.

```bash
cd /opt/sredi-svoih-app
cat > infra/env/.env.api.production <<EOF
APP_NAME=sredi-svoih-api
APP_ENV=production
API_VERSION=0.1.0
GIT_SHA=${GIT_SHA}
LOG_LEVEL=INFO

DATABASE_URL=postgresql+asyncpg://sredi_api_runtime:${API_RUNTIME_DB_PASSWORD}@api_postgres:5432/sredi_api
API_JWT_SECRET=${API_JWT_SECRET}
API_TOKEN_HASH_SECRET=${API_TOKEN_HASH_SECRET}
API_JWT_ISSUER=sredi-svoih-api
API_JWT_AUDIENCE=sredi-svoih-app
MIGRATION_ACCEPT_SUPABASE_JWT=false

API_EMAIL_ENABLED=false
API_CORS_ALLOWED_ORIGINS=https://admin.example.invalid,https://public-web.example.invalid
PUBLIC_WEB_BASE_URL=https://public-web.example.invalid
API_PUBLIC_APP_BASE_URL=https://public-app.example.invalid

API_OBJECT_STORAGE_ENABLED=false
API_OBJECT_STORAGE_ENDPOINT_URL=
API_OBJECT_STORAGE_PUBLIC_ENDPOINT_URL=
API_OBJECT_STORAGE_REGION=ru-1
API_OBJECT_STORAGE_BUCKET=
API_OBJECT_STORAGE_EVENT_IMAGES_BUCKET=event-images
API_OBJECT_STORAGE_ACCESS_KEY_ID=
API_OBJECT_STORAGE_SECRET_ACCESS_KEY=
API_OBJECT_STORAGE_PATH_STYLE=false
API_EVENT_IMAGE_PUBLIC_BASE_URL=

API_PUSH_ENABLED=false
API_PUSH_PRODUCTION_SIGNOFF=false
API_PRIVACY_ERASURE_WORKER_ENABLED=false
EOF
chmod 600 infra/env/.env.api.production
```

The API runtime connects with the least-privilege runtime role. The runtime
role cannot create or alter database objects, create roles, read the
privacy-erasure evidence tables or read `alembic_version`. The bootstrap and
migrator credentials never appear in this file.

The placeholder object-storage region is inert while
`API_OBJECT_STORAGE_ENABLED=false`; replace it with the provider's real region
when S3 is approved.

The `.invalid` origins and public URLs above remain accepted by the startup
validation in section 12: they are deliberately inert bootstrap placeholders
that authorize no real browser origin. They are not public cutover values.

The migrator and the privacy-erasure worker have their own environment files
so that no service ever receives another service's database credential. Each
file carries the same backend-only application contract, because the same
fail-closed production validation applies to them, and each file carries its
own database URL in `API_DB_DSN`.

```bash
cd /opt/sredi-svoih-app
umask 077
cat > infra/env/.env.migrator.production <<EOF
APP_NAME=sredi-svoih-api
APP_ENV=production
API_VERSION=0.1.0
GIT_SHA=${GIT_SHA}
LOG_LEVEL=INFO

API_DB_DSN=postgresql+asyncpg://sredi_api_migrator:${API_MIGRATOR_DB_PASSWORD}@api_postgres:5432/sredi_api

API_JWT_SECRET=${API_JWT_SECRET}
API_TOKEN_HASH_SECRET=${API_TOKEN_HASH_SECRET}
API_JWT_ISSUER=sredi-svoih-api
API_JWT_AUDIENCE=sredi-svoih-app
MIGRATION_ACCEPT_SUPABASE_JWT=false

API_EMAIL_ENABLED=false
API_CORS_ALLOWED_ORIGINS=https://admin.example.invalid,https://public-web.example.invalid
PUBLIC_WEB_BASE_URL=https://public-web.example.invalid
API_PUBLIC_APP_BASE_URL=https://public-app.example.invalid

API_OBJECT_STORAGE_ENABLED=false
API_PUSH_ENABLED=false
API_PUSH_PRODUCTION_SIGNOFF=false
API_PRIVACY_ERASURE_WORKER_ENABLED=false
EOF

cat > infra/env/.env.worker.production <<EOF
APP_NAME=sredi-svoih-api
APP_ENV=production
API_VERSION=0.1.0
GIT_SHA=${GIT_SHA}
LOG_LEVEL=INFO

API_DB_DSN=postgresql+asyncpg://sredi_api_erasure:${API_ERASURE_DB_PASSWORD}@api_postgres:5432/sredi_api

API_JWT_SECRET=${API_JWT_SECRET}
API_TOKEN_HASH_SECRET=${API_TOKEN_HASH_SECRET}
API_JWT_ISSUER=sredi-svoih-api
API_JWT_AUDIENCE=sredi-svoih-app
MIGRATION_ACCEPT_SUPABASE_JWT=false

API_EMAIL_ENABLED=false
API_CORS_ALLOWED_ORIGINS=https://admin.example.invalid,https://public-web.example.invalid
PUBLIC_WEB_BASE_URL=https://public-web.example.invalid
API_PUBLIC_APP_BASE_URL=https://public-app.example.invalid

API_OBJECT_STORAGE_ENABLED=false
API_PUSH_ENABLED=false
API_PUSH_PRODUCTION_SIGNOFF=false
API_PRIVACY_ERASURE_WORKER_ENABLED=false
EOF

chmod 600 infra/env/.env.migrator.production infra/env/.env.worker.production
```

Neither file may define `DATABASE_URL`. `DATABASE_URL` takes precedence over
`API_DB_DSN`, so a stray `DATABASE_URL` in either file would silently
downgrade that service to the runtime credential.

A password that contains reserved URL characters must be percent-encoded
inside a connection URL. The generated values are hexadecimal and need no
encoding, but a rotated or operator-chosen password can contain characters
such as `@`, `:` or `/`. The one-shot bootstrap service is not affected:
it receives the connection parts separately and the privilege tool encodes
the password itself.

After all four files have been written, remove the secrets from the
interactive shell variables:

```bash
unset POSTGRES_PASSWORD API_JWT_SECRET API_TOKEN_HASH_SECRET GIT_SHA
unset API_MIGRATOR_DB_PASSWORD API_RUNTIME_DB_PASSWORD
unset API_ERASURE_DB_PASSWORD API_BACKUP_DB_PASSWORD
```

## 6. Verify permissions and Git isolation

Do not display file contents.

```bash
cd /opt/sredi-svoih-app
stat -c '%a %U:%G %n' \
  infra/env/.env.compose.production \
  infra/env/.env.api.production \
  infra/env/.env.migrator.production \
  infra/env/.env.worker.production
git status --short
git check-ignore -v \
  infra/env/.env.compose.production \
  infra/env/.env.api.production \
  infra/env/.env.migrator.production \
  infra/env/.env.worker.production
```

Expected security properties:

```text
mode: 600
owner: deploy
git status: no tracked changes caused by the secret files
both secret paths: ignored
```

If permissions are broader than `0600`, fix them before any Compose command:

```bash
chmod 600 infra/env/.env.compose.production infra/env/.env.api.production
```

## 7. Validate Compose without printing resolved secrets

Use quiet validation. Do not use plain `docker compose config` with real
production env files because the rendered configuration can expose resolved
credentials in terminal scrollback or logs.

```bash
cd /opt/sredi-svoih-app
sudo docker compose \
  --env-file infra/env/.env.compose.production \
  -f infra/docker-compose.prod.yml \
  config --quiet
```

The command must exit successfully and produce no rendered configuration.

Before starting services, also confirm the checked-in Compose file still has
the expected network boundary:

```bash
git grep -n '127.0.0.1:8000:8000' -- infra/docker-compose.prod.yml
git grep -n 'api_postgres:' -- infra/docker-compose.prod.yml
```

Do not add a PostgreSQL `ports:` mapping and do not change the API binding to
`0.0.0.0:8000`.

## 8. DNS state for this deployment

The current production API hostname is:

```text
api.sredisvoihapp.ru
```

The current production A record resolves to the Timeweb production host
`147.45.154.166`.

For owner-run production work:

- do not change DNS as part of secret bootstrap or rotation;
- do not put DNS-provider credentials into either production env file;
- DNS credentials are infrastructure-management credentials, not API runtime
  secrets;
- any future hostname/IP cutover requires a separate controlled DNS, Nginx,
  TLS, CORS, client-build, and public-URL change. It does not require moving
  the PostgreSQL volume merely because the hostname changes.

## 9. S3 decision gate

Object storage is deliberately disabled for the first API/PostgreSQL health
start:

```text
API_OBJECT_STORAGE_ENABLED=false
```

Before enabling it, record and verify all of the following outside the
repository:

- provider and Russian region/data-location evidence;
- private avatar bucket name;
- event-image bucket name and public-read policy required by the current event
  image contract;
- API endpoint URL;
- public object endpoint or event-image public base URL;
- path-style versus virtual-host addressing requirement;
- least-privilege access key scoped only to the required buckets/actions;
- lifecycle, backup/recovery, CORS, and object deletion behavior.

Only after that review should the owner replace the disabled S3 fields in
`infra/env/.env.api.production`, validate the API configuration, and enable
`API_OBJECT_STORAGE_ENABLED=true`.

Do not put S3 credentials in `apps/admin`, `apps/web`, Expo/mobile env, GitHub
issues, PR bodies, or committed examples.

## 10. First controlled service-start order

After the secret files and quiet Compose validation pass, use this order:

```text
1. PostgreSQL only
2. wait for PostgreSQL health
3. build/select the approved immutable API image
4. run the owner-controlled Alembic migration service once
5. start FastAPI
6. verify host sockets
7. verify local /health
8. verify public HTTPS /health and /version
9. only then prepare client URL/CORS cutover
```

The concrete service commands belong to the next deployment step. Do not start
PostgreSQL as part of secret-file creation merely to test this checklist.

## 11. Stop conditions

Stop the deployment before starting PostgreSQL if any of these are true:

- a real secret appears in `git diff`, `git status`, terminal output intended
  for sharing, or a committed file;
- either production env file is not ignored;
- either production env file is readable by group/others;
- `docker compose ... config --quiet` fails;
- the API Compose binding is not `127.0.0.1:8000:8000`;
- PostgreSQL gains a host/public port mapping;
- the checked-out commit is not the intended approved production commit;
- TLS/renewal validation is not complete;
- an optional dependency is required but has not been reviewed/configured;
- the fail-closed configuration validation in section 12 rejects the current
  owner-managed env file;
- the owner-only validation command in section 12 was not run against the
  exact release being deployed.

## 12. Fail-closed production configuration validation

`apps/api/app/core/config.py` validates the complete settings contract when
`APP_ENV=production` (matched case-insensitively after trimming). Validation
runs while settings are constructed, so the FastAPI application, Alembic and
the privacy-erasure worker all refuse to start before serving a request,
opening a database connection or running a migration. The shared API service
in `infra/docker-compose.prod.yml` additionally forces `APP_ENV=production`
for the backend, migration and privacy-erasure services; Compose gives that
mapping precedence over the owner-managed env file, so the production topology
cannot fall back to local development mode.

Local, test and other non-production environments are not subject to these
rules and keep their existing behavior.

Validation errors contain only trusted setting names and controlled reasons.
They never contain secret values, passwords, tokens, connection strings, URLs
or other configuration values, including in tracebacks and logs: framework-
generated validation errors are reduced to the setting name and a fixed,
controlled reason, raw exception messages and validation context are never
interpolated, and exception chaining is suppressed so the original exception
cannot appear in a traceback or log.

### Required production configuration

- `APP_ENV=production`, enforced by the production Compose file.
- `DATABASE_URL`: an explicit `postgresql+asyncpg` URL with a host, a valid
  port and a database name that points to the private database.
- `API_JWT_SECRET` and `API_TOKEN_HASH_SECRET`: independently generated
  secrets of at least 32 random bytes each. The length and variety checks are
  a minimum hygiene gate; they do not prove that a value is random.
- `API_CORS_ALLOWED_ORIGINS`: a non-empty comma-separated allowlist of exact
  HTTPS origins (`scheme://host[:port]`).
- `PUBLIC_WEB_BASE_URL` and `API_PUBLIC_APP_BASE_URL`: absolute HTTPS URLs.
  The participant-session cookie contract is unchanged: the secure flag is
  still derived from `PUBLIC_WEB_BASE_URL` and is always secure in production.
- `MIGRATION_ACCEPT_SUPABASE_JWT=false`.
- Every enabled integration must satisfy its existing contract. Disabled
  integrations require no credentials.

### Explicit rejection conditions

Signing and hashing secrets:

- `API_JWT_SECRET` or `API_TOKEN_HASH_SECRET` is unset, empty, shorter than 32
  bytes, equal to a built-in development default or other committed
  local/example value, an example placeholder, a known weak value, or a
  repeated or low-variety value.
- `API_JWT_SECRET` and `API_TOKEN_HASH_SECRET` are identical.

Database and legacy compatibility:

- `DATABASE_URL` is unset, empty, equal to the built-in local development DSN,
  a placeholder, not a `postgresql+asyncpg` URL with a host and database name,
  has a malformed, non-numeric, empty, zero or out-of-range port, contains
  whitespace, control characters or a malformed hostname, or targets a loopback
  host (including `localhost` and `.localhost` names with a trailing DNS root
  dot).
- `MIGRATION_ACCEPT_SUPABASE_JWT` is enabled.

CORS and public URLs:

- `API_CORS_ALLOWED_ORIGINS` is empty, contains an empty entry, or contains a
  wildcard, an HTTP origin, a malformed origin, an origin with credentials, a
  path (including a trailing slash), a query, a fragment, the default HTTPS
  port, a non-lowercase host, a loopback, private or non-public address,
  localhost, a single-label host, or a `.local`, `.localhost`, `.internal` or
  `.test` host.
- `PUBLIC_WEB_BASE_URL` or `API_PUBLIC_APP_BASE_URL` is not an absolute HTTPS
  URL, contains credentials, a query or a fragment, has a malformed,
  non-numeric, empty, zero or out-of-range port, contains whitespace, control
  characters or a malformed hostname, or targets a loopback host (including
  `localhost` and `.localhost` names with a trailing DNS root dot).

The documented `.invalid` bootstrap origins and public URLs
(`https://admin.example.invalid`, `https://public-web.example.invalid`,
`https://public-app.example.invalid`) remain valid. They are deliberately
inert placeholders that authorize no real browser origin; they are not public
cutover values and are replaced only through the reviewed CORS/public-URL
cutover.

Enabled integrations:

- `API_EMAIL_ENABLED=true` without `API_EMAIL_SMTP_HOST` or
  `API_EMAIL_FROM_ADDRESS`; with a placeholder or development SMTP host
  (loopback, single-label such as `api_mailpit`, or a `.local`, `.localhost`,
  `.internal` or `.test` suffix); with the built-in placeholder sender; with
  only one of SMTP username and password; or with
  `API_EMAIL_SMTP_STARTTLS=false`.
- `API_OBJECT_STORAGE_ENABLED=true` without HTTPS
  `API_OBJECT_STORAGE_ENDPOINT_URL` and
  `API_OBJECT_STORAGE_PUBLIC_ENDPOINT_URL` with valid ports and well-formed
  hostnames; without region, bucket, event-image bucket, access key id,
  secret access key or `API_EVENT_IMAGE_PUBLIC_BASE_URL`; with an
  `API_EVENT_IMAGE_PUBLIC_BASE_URL` that uses HTTP, a loopback host, a
  development host (single-label, `.local`, `.localhost`, `.internal` or
  `.test`) or a non-public IP address (multicast, unspecified, loopback,
  private, link-local or reserved); or with placeholder or committed local
  values.
- `API_PRIVACY_ERASURE_WORKER_ENABLED=true` without object storage or email
  enabled; without `API_PRIVACY_ERASURE_NOTIFICATION_KEY_B64` (valid base64 for
  exactly 32 bytes), `API_PRIVACY_ERASURE_NOTIFICATION_KEY_ID` or an explicit
  `API_PRIVACY_ERASURE_NOTIFICATION_DELIVERY_WINDOW_HOURS`; with the committed
  local notification key; or with an invalid
  `API_PRIVACY_ERASURE_REGISTER_PREFIX`. The conditional financial-retention
  duration stays a runtime fail-closed gate and is not a startup requirement.
- `API_PUSH_ENABLED=true` with `API_PUSH_PRODUCTION_SIGNOFF=true` and a
  non-HTTPS Expo send or receipts URL, an Expo URL with a malformed,
  non-numeric, empty, zero or out-of-range port, or a placeholder access token.
  `API_PUSH_ENABLED=true` without sign-off does not block startup: the API,
  Alembic and unrelated workers start, and push sending stays prohibited by the
  unchanged runtime sign-off gate in `push_sending_allowed`.

### Safe validation commands (owner-only)

Run on the production host after the intended release is checked out. Neither
command prints configuration values.

```bash
cd /opt/sredi-svoih-app
sudo docker compose \
  --env-file infra/env/.env.compose.production \
  -f infra/docker-compose.prod.yml \
  config --quiet

sudo docker compose \
  --env-file infra/env/.env.compose.production \
  -f infra/docker-compose.prod.yml \
  run --rm --no-deps api_backend \
  python -c "from app.core.config import get_settings; get_settings(); print('production configuration OK')"
```

The first command renders nothing and only validates the Compose file. The
second loads the owner-managed API env file inside the approved image and
prints either `production configuration OK` or the sanitized list of offending
setting names. `--no-deps` keeps PostgreSQL stopped, `run` publishes no port,
and no database connection is opened.

### Owner-only pre-deployment validation

- [ ] The intended immutable release is checked out and recorded.
- [ ] Both owner-managed env files remain ignored, mode `0600`, and unchanged
      unless a reviewed change is part of this release.
- [ ] `docker compose ... config --quiet` succeeds without output.
- [ ] The configuration validation command above reports
      `production configuration OK` for that exact release.
- [ ] Every enabled optional integration has its reviewed configuration;
      disabled integrations stay disabled.
- [ ] The `.invalid` bootstrap origins are still in place, or a reviewed
      CORS/public-URL cutover is part of this release.

### Release stop conditions

Stop the release if any of these are true:

- the configuration validation command reports any offending setting;
- validation was not run against the exact release being deployed;
- passing validation would require weakening validation, changing an
  enablement flag, recreating an env file or rotating a credential merely to
  satisfy the check;
- a real secret, password, token or connection string appears in any output,
  diff, log or report;
- the deployed configuration differs from the validated configuration.

### Recovery if configuration validation fails

1. Read the reported setting names. They are safe to share; the values are
   not.
2. Correct only the offending settings in the owner-managed env file
   (`infra/env/.env.api.production`, mode `0600`) without printing it. Do not
   recreate the file or change unrelated values.
3. Re-run the validation command until it reports
   `production configuration OK`, then continue the normal deployment order.
4. If a secret is genuinely weak, a placeholder, too short or reused between
   the two secrets, rotation is a separate reviewed owner operation with its
   own consequences: a new `API_JWT_SECRET` invalidates issued access tokens,
   and a new `API_TOKEN_HASH_SECRET` invalidates hashed auth tokens, invite
   codes and derived session hashes and changes the erasure-register key
   fingerprint. Follow the rotation/incident procedure instead of working
   around validation.
5. Validation never modifies data, schema, credentials or PostgreSQL roles. If
   a service must be stopped after a failed start, use the normal owner-run
   service commands.

## Manual smoke

Not run by the agent. Manual production verification is performed by the
project owner.

After merging changes to this runbook, the owner verifies that:

- both production secret paths are ignored;
- generated files use mode `0600`;
- quiet Compose validation succeeds without rendering secrets;
- the fail-closed configuration validation in section 12 passes for the
  deployed configuration;
- optional services remain disabled;
- no PostgreSQL or FastAPI service is started until the next explicit
  deployment step.
