# PostgreSQL least-privilege role cutover runbook

## Purpose and operating boundary

This owner-run runbook describes how to move an existing PostgreSQL deployment
onto the least-privilege role split introduced by the PostgreSQL runtime
hardening work. It is a plan and a verification procedure. The agent that
prepared it did not run any part of it against production, does not hold
production credentials, and this document does not authorize a production
change.

Merge is not deployment. Every command below is owner-operated, on the
production host, inside an approved change window, with the release that is
actually being promoted.

| Label | Meaning |
| --- | --- |
| **Repository-defined** | A checked-in path, setting, behavior or command verified in this repository. |
| **Placeholder** | An illustrative value in angle brackets; never use it unchanged. |
| **Owner decision** | A production choice that must be approved and recorded by the owner. |
| **Secret** | Supplied only through the owner-approved production secret-management mechanism. |
| **Assumption** | Something that is not verified by this repository and must be confirmed against the live database before it is relied on. |

## Roles

The split creates four service roles plus one administrative role that already
exists.

| Role | Purpose | Login | Notes |
| --- | --- | --- | --- |
| `<existing-bootstrap-role>` | Database administration and break-glass access. | yes | The role named by `POSTGRES_USER` in the owner-managed Compose env file. Its attributes are an **Assumption** until phase 1 verifies them. |
| `sredi_api_migrator` | Owns the application schema and every object in it. Runs Alembic and applies the privilege matrix. | yes | Never injected into the API runtime. |
| `sredi_api_runtime` | The FastAPI request path, including the admin routes and the importer. | yes | Read and write access to the application surface only. |
| `sredi_api_erasure` | The privacy-erasure worker process. | yes | Erase-lifecycle surface only. |
| `sredi_api_backup` | Logical backup identity. | yes | Read-only on the whole application schema. |

All four new roles are created with `NOSUPERUSER`, `NOCREATEDB`,
`NOCREATEROLE`, `NOINHERIT` and `NOBYPASSRLS`. No new role is a member of
another role, so no role can inherit administrative privileges.

## Repository-defined facts

These are verified in this repository and do not need to be re-derived on the
host.

- The canonical privilege matrix lives in `apps/api/app/db/privileges.py`.
  It is the single source of truth for the per-table grants and it is applied
  by the same code in the cutover and in the automated tests.
- The privilege tool is a module of the API image:
  `python -m app.db.privileges --bootstrap | --apply | --verify`.
- The matrix contains column-level grants where a table-level grant would be
  broader than the workflow allows. The admin audit entry is written with an
  INSERT that returns the generated identifier and timestamp, and PostgreSQL
  requires the SELECT privilege on the columns a statement returns, so the
  runtime role holds SELECT on exactly those two columns and no table-level
  SELECT on that table at all.
- A DELETE needs the SELECT privilege on the columns it reads in its WHERE
  clause. The privacy-erasure worker deletes prayer activity, push
  notification and synced contact rows by owner, so it holds SELECT on the
  owner column only. It can remove a prayer row but can never read what was
  prayed.
- The bootstrap step transfers the ownership of the application tables, the
  Alembic revision table and the application functions to the migrator role.
  Functions installed by an extension keep their extension ownership, and
  objects outside the canonical application table list are left untouched.
- The verify step exits with a nonzero status when a role is missing, an
  effective privilege differs from the matrix, a role attribute is wrong, a
  role is a member of another role or can assume an administrative role, an
  ownership does not match, a forbidden privilege or a grant option is
  present, a column is granted to PUBLIC, or the backup matrix does not
  cover a table.
- The column grants are compared in both directions: a missing required
  column grant and an unexpected extra column grant are both reported, and a
  column grant option is reported as well as a column grant to PUBLIC.
- Every role attribute is checked against its definition, the migrator
  included, and a role that may not log in is reported as well.
- The bootstrap connection can be assembled from discrete parts
  (`API_PRIVILEGES_HOST`, `_PORT`, `_DATABASE`, `_USER`,
  `_PASSWORD`). The password is percent-encoded when the connection URL is
  built, so a generated password may contain reserved URL characters.
- The tool never reads `DATABASE_URL`. It uses `API_PRIVILEGES_DSN` when it
  is set and otherwise falls back to `API_DB_DSN`, so the steady-state API
  runtime credential can never be used to change privileges.
- `infra/docker-compose.prod.yml` gives each service its own owner-managed
  environment file: `API_ENV_FILE` for the API runtime, `MIGRATE_ENV_FILE`
  for the migrator and `PRIVACY_WORKER_ENV_FILE` for the privacy-erasure
  worker. The one-shot `api_postgres_roles` service is behind the
  `bootstrap` profile and is never part of the steady-state topology.
- The migrator service runs `alembic upgrade head` and then
  `python -m app.db.privileges --apply`, so the matrix is reapplied after
  every migration.
- PostgreSQL grants nothing to `PUBLIC` on tables and sequences by default,
  and PostgreSQL 16 grants `PUBLIC` the default `EXECUTE` privilege on new
  functions. The tool therefore revokes the default `PUBLIC` function
  execute grant explicitly.
- Objects created after the cutover receive no grant for any service role
  until the matrix is updated in the same change as the migration that
  creates them. This is deliberate and fail-closed.

## Assumptions that must be verified first

- **The bootstrap role is not assumed to be a superuser.** The example
  Compose configuration uses `POSTGRES_USER`, and the container image
  creates that role as a superuser in a fresh cluster. An already initialized
  production database may have a different role, and its attributes must be
  read in phase 1 rather than assumed.
- The bootstrap role is assumed to own the application schema and its objects,
  because it created them. If it does not, phase 1 reports it and phase 4
  stops.
- The production database name, host and port are assumed to match
  `sredi_api` on the private database network. Confirm them in phase 1.
- The owner-managed production env files are assumed to exist and to be
  ignored by Git and mode `0600`. Confirm that before anything else.

## Prerequisites

- [ ] The intended immutable release is checked out and recorded.
- [ ] Both existing owner-managed env files are still ignored and mode
      `0600`: `infra/env/.env.compose.production` and
      `infra/env/.env.api.production`.
- [ ] A fresh logical backup exists and its artifact ID, checksum and
      restore-test result are recorded. See
      [backup and restore](postgres-backup-restore.md). A backup that has not
      been restore-tested is not a valid rollback point.
- [ ] An isolated disposable restore database is available and separate from
      production.
- [ ] The owner has recorded a rollback decision maker and a change window.
- [ ] The four new role passwords have been generated independently and are
      available through the approved secret mechanism. They are never typed
      into a ticket, a chat, a log or a shell history.

## Phase 1 — read-only verification of the live database

Everything in this phase is read-only. Run it before any change, and keep the
output as the baseline evidence for the change record.

```bash
cd /opt/sredi-svoih-app
sudo docker compose \
  --env-file infra/env/.env.compose.production \
  -f infra/docker-compose.prod.yml \
  exec -T api_postgres \
  psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
  -c "SELECT rolname, rolsuper, rolcreaterole, rolcreatedb, rolinherit, rolbypassrls, rolcanlogin FROM pg_roles ORDER BY rolname;"
```

Read-only checks, in the owner-approved session:

```sql
-- attribute of the bootstrap role
SELECT rolname, rolsuper, rolcreaterole, rolcreatedb, rolbypassrls
FROM pg_roles WHERE rolname = current_user;

-- who owns the application schema and its objects
SELECT nspname, pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'public';
SELECT tableowner, count(*) FROM pg_tables WHERE schemaname = 'public' GROUP BY tableowner;

-- every explicit grant on the application schema
SELECT grantee, table_name, privilege_type
FROM information_schema.role_table_grants
WHERE table_schema = 'public' ORDER BY grantee, table_name, privilege_type;

-- database level defaults, including the PUBLIC defaults
SELECT datname, datacl FROM pg_database WHERE datname = current_database();

-- role memberships that would inherit privileges
SELECT granted.rolname AS role, member.rolname AS member_of
FROM pg_auth_members m
JOIN pg_roles member ON member.oid = m.member
JOIN pg_roles granted ON granted.oid = m.roleid;

-- host based access rules
SELECT type, database, user_name, address, auth_method FROM pg_hba_file_rules;
```

Stop and report if any of these is true:

- the bootstrap role is not the owner of the application schema;
- the bootstrap role cannot create roles or alter role passwords;
- an unknown role or an unexpected `PUBLIC` grant holds application data;
- `pg_hba_file_rules` allows broad password access that the owner did not
  intend.

## Phase 2 — fresh backup and isolated restore

Take a fresh logical backup immediately before the cutover and restore it into
the isolated disposable database. Follow
[backup and restore](postgres-backup-restore.md) in full. Record the artifact
ID, the checksum, the restore duration, the migration state and the pass
result. Do not continue into phase 3 without a successful restore test.

## Phase 3 — create the separate roles and credentials

The roles are created by the one-shot bootstrap service. It is behind the
`bootstrap` profile, it uses the administrative credential, and it is never
part of the steady-state topology.

1. Add the four role passwords to the owner-managed Compose env file, next to
   `POSTGRES_PASSWORD`:

   ```bash
   cd /opt/sredi-svoih-app
   umask 077
   API_MIGRATOR_DB_PASSWORD="$(openssl rand -hex 32)"
   API_RUNTIME_DB_PASSWORD="$(openssl rand -hex 32)"
   API_ERASURE_DB_PASSWORD="$(openssl rand -hex 32)"
   API_BACKUP_DB_PASSWORD="$(openssl rand -hex 32)"
   ```

   Write them into `infra/env/.env.compose.production` without printing
   them, keep the file at mode `0600`, and unset the shell variables
   afterwards.

2. Run the bootstrap step:

   ```bash
   sudo docker compose \
     --env-file infra/env/.env.compose.production \
     -f infra/docker-compose.prod.yml \
     --profile bootstrap run --rm api_postgres_roles
   ```

   The step is idempotent. It creates the four roles, sets their attributes
   and passwords, hands the `public` schema to the migrator role, transfers
   the ownership of the canonical application tables, the Alembic revision
   table and the application functions to the migrator role, and revokes the
   database-level `PUBLIC` defaults. Functions installed by an extension and
   objects outside the canonical application table list are not touched.

   The step never revokes a membership and never removes an unrelated role.
   An unexpected membership is reported by the verify step and has to be
   resolved by the owner.

   If the step reports that a statement was refused, do not work around it.
   The refusal names the statement that the database rejected; the owner
   decides whether the administrative role needs an attribute that it does
   not have.

## Phase 4 — safe schema ownership transfer

The ownership transfer happens inside the bootstrap step of phase 3, because
only the current owner or an administrative role can move ownership. It is
listed separately because it is the irreversible part of the cutover.

Before the transfer, confirm that a restore test exists. After the transfer,
confirm that the migrator role owns the schema and the objects:

```sql
SELECT nspname, pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'public';
SELECT tableowner, count(*) FROM pg_tables WHERE schemaname = 'public' GROUP BY tableowner;
```

Every application table must now be owned by `sredi_api_migrator`. If any
object is still owned by another role, the transfer did not complete for that
object; identify it with `ALTER TABLE ... OWNER TO` executed by the current
owner before continuing.

The bootstrap step does not delete anything. No application data is moved,
rewritten or dropped by this phase.

## Phase 5 — apply the explicit table privilege grants

```bash
sudo docker compose \
  --env-file infra/env/.env.compose.production \
  -f infra/docker-compose.prod.yml \
  --profile migration run --rm api_migrate
```

The service runs `alembic upgrade head` and then
`python -m app.db.privileges --apply`. The apply step revokes every
existing grant for the service roles on the application schema, revokes the
`PUBLIC` defaults on tables, sequences and functions, grants each service
role exactly the verbs listed in `apps/api/app/db/privileges.py`, and sets
the fail-closed default privileges for objects created later.

If the apply step is refused, the migrator role does not own an object that
the matrix grants on. The refusal names the statement; fix the ownership
first and re-run the step.

The matrix itself is reviewable before the cutover:

```bash
cd /opt/sredi-svoih-app
git grep -n "" -- apps/api/app/db/privileges.py
```

## Phase 6 — separate the credentials and recreate the services

Create the two new owner-managed env files from the committed examples. Both
are ignored by Git and must be mode `0600`.

```bash
cd /opt/sredi-svoih-app
cp infra/env/migrator.prod.env.example infra/env/.env.migrator.production
cp infra/env/worker.prod.env.example infra/env/.env.worker.production
chmod 600 infra/env/.env.migrator.production infra/env/.env.worker.production
```

Fill in the real values without printing them:

- `API_DB_DSN` in the migrator file is the migrator-role URL;
- `API_DB_DSN` in the worker file is the erasure-role URL;
- both files carry the same backend-only application contract as the API
  file, because the same fail-closed production validation applies to the
  migration service and to the worker;
- neither file may define `DATABASE_URL`. `DATABASE_URL` takes precedence
  over `API_DB_DSN`, so a stray `DATABASE_URL` in either file would
  silently downgrade that service to the runtime credential.

The committed Compose file carries the connection parts of the
administrative role separately and never embeds a password in a connection
URL. The rendered Compose configuration still contains the resolved
environment values, so validate it with `config --quiet` and never paste a
rendered configuration into a ticket, a chat or a log.

Point the Compose env file at the two new files:

```bash
cd /opt/sredi-svoih-app
# edit infra/env/.env.compose.production
MIGRATE_ENV_FILE=./env/.env.migrator.production
PRIVACY_WORKER_ENV_FILE=./env/.env.worker.production
```

Change the API runtime file so that `DATABASE_URL` uses the runtime-role
credential, then validate and recreate the services:

```bash
sudo docker compose \
  --env-file infra/env/.env.compose.production \
  -f infra/docker-compose.prod.yml \
  config --quiet

sudo docker compose \
  --env-file infra/env/.env.compose.production \
  -f infra/docker-compose.prod.yml \
  up -d --force-recreate api_backend
```

The bootstrap credential is never injected into `api_backend`,
`api_migrate` or `api_privacy_erasure_worker`. Verify that with the
read-only check in phase 10.

## Phase 7 — rotate the existing bootstrap password

The bootstrap role is the break-glass identity. Its password is a
long-lived secret that has been exposed to every operator that ever used the
database. Rotate it once the split works.

1. Generate the new password without printing it.
2. Change it in the owner-managed Compose env file, because the Compose
   file starts the database container with that credential.
3. Recreate the database container so it picks up the new value:

   ```bash
   sudo docker compose \
     --env-file infra/env/.env.compose.production \
     -f infra/docker-compose.prod.yml \
     up -d --force-recreate api_postgres
   ```

   The database keeps its named volume. Recreating the container does not
   delete data.

4. Confirm that the new password works and that the old one does not, from a
   read-only session, and then retire the old value from every operator
   credential store.

Record the rotation in the change record. Do not rotate the JWT, token-hashing
or privacy-notification keys as part of this change; those are separate
operations with separate consequences.

## Phase 8 — restrict pg_hba administrative access

The database is on a private network and has no published port, so the
network boundary is the first control. `pg_hba` is the second one.

- Keep `host` rules for the application network that allow the three
  service roles, with their own passwords.
- Restrict the remaining `host` rules for the administrative role to the
  operator source networks the owner has approved, or replace them with a
  reviewed bastion path.
- Do not add a rule that allows `trust`.
- Do not add a rule that allows the administrative role from `0.0.0.0/0` or
  from a broad IPv6 prefix.

Apply the reviewed file with `SELECT pg_reload_conf()` and verify with
`pg_hba_file_rules` before and after. Keep a copy of the previous file until
the change record is closed.

## Phase 9 — retire the obsolete runtime credentials

After the API runtime has been recreated with the runtime-role credential and
verified:

- remove the old application credential from the owner-managed API env file
  and replace it with the runtime-role credential;
- remove the old credential from the operator credential stores;
- confirm that the old credential no longer authenticates, with a read-only
  connection attempt that is expected to fail;
- keep the administrative credential only in the break-glass path.

## Phase 10 — verification

Run the read-only report and compare it with the intended matrix:

```bash
sudo docker compose \
  --env-file infra/env/.env.compose.production \
  -f infra/docker-compose.prod.yml \
  --profile migration run --rm api_migrate \
  python -m app.db.privileges --verify
```

The report exits with a nonzero status when anything below does not hold.
Treat a nonzero exit as a failed gate, not as information.

Verify, read-only:

- `sredi_api_runtime` has no privilege on
  `privacy_destruction_evidence`,
  `privacy_erasure_notification_outbox`,
  `privacy_retained_financial_evidence`,
  `privacy_financial_review_evidence`, `community_contacts` and
  `alembic_version`;
- `sredi_api_runtime` cannot create a table, create a role or read the
  migration state;
- `sredi_api_migrator` owns the schema and the application tables and can
  run the migrations;
- `sredi_api_erasure` can write the erasure evidence tables and cannot
  reach the rest of the runtime surface;
- `sredi_api_backup` can read every application table and cannot write;
- the logical backup is taken with the backup identity and restored with the
  migrator identity, and the restored database carries the same effective
  privileges as the source;
- no service role is a member of another role, and none of them is a
  superuser;
- the bootstrap and migrator credentials do not appear in any steady-state
  service environment;
- the API is still published only on `127.0.0.1:8000:8000` and PostgreSQL
  still has no published host port.

Then verify the application itself with the owner-only manual smoke
checklist from the pull request.

## Rollback

The cutover is reversible, and it is reversible without touching data.

1. Stop the API and the privacy-erasure worker.
2. Point the API env file back at the previous credential and recreate
   `api_backend`. The previous credential still works as long as the old
   role has not been dropped and its grants have not been revoked.
3. If the previous grant state is needed as well, re-apply it with the
   administrative role. The matrix is code, so the previous state is the
   previous revision of `apps/api/app/db/privileges.py`.
4. Do not run `alembic downgrade`. The cutover changes no schema and no
   data, so no migration rollback is required or allowed.
5. Do not restore a backup. A backup restore is a separate owner-approved
   incident procedure, not a cutover rollback.

## Residual risks

- **Foreign-key cascades bypass table privileges.** PostgreSQL performs
  referential actions with the privileges of the system, not of the deleting
  role. A role that may delete a parent row can therefore delete rows in a
  child table it has no privilege on. The automated boundary tests assert
  this behaviour explicitly: the erasure role deletes an account and the
  cascade removes the participant session rows, even though that role holds
  no delete privilege on the session table. Deleting a parent row is
  therefore always a wider write than the delete privilege on that parent
  suggests.
- **A locking read requires the update privilege.** PostgreSQL requires the
  `UPDATE` privilege for `SELECT ... FOR UPDATE`, so the runtime role
  holds `UPDATE` on a few tables it otherwise only reads. The matrix grants
  it explicitly and the reason is recorded next to the matrix.
- **The trigger functions are not `SECURITY DEFINER`.** They execute with
  the privileges of the invoking role, so a role that writes
  `event_registration_form_fields` also needs read access to
  `event_registration_forms`. The matrix reflects that dependency.
- **The backup role can read everything.** A logical backup of the whole
  database requires read access to every table, including the privacy
  evidence tables. That is inherent to the backup requirement, and it is why
  the backup identity is separate from the API runtime and is not reachable
  from the application.
- **New objects are fail-closed.** A migration that creates a table and a
  matrix change that grants access on it must land in the same change. If
  the matrix is not updated, the new table is unreachable for the service
  roles and the application fails closed.
- **A locking read needs the update privilege.** PostgreSQL requires the
  `UPDATE` privilege for `SELECT ... FOR UPDATE`, so the runtime role
  holds `UPDATE` on the community row it locks and on the rows it locks
  during an import or a contact deletion. The matrix grants it explicitly.
- **A returned column needs the select privilege.** An INSERT that returns a
  generated column needs the SELECT privilege on that column. The runtime
  role holds SELECT on the returned audit columns only, and the audit table
  stays unreadable for the runtime role as a whole.
