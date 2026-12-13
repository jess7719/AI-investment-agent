# Fieldnote on AWS with PostgreSQL

The AWS deployment runs the Python application and PostgreSQL together on one
Lightsail Linux server. This keeps the database off the public network and avoids
the fixed cost of a separate managed database. The smallest IPv4 server bundle is
`nano_3_0` ($5/month before credits, tax, and any excess usage). It has limited
memory; the deployment uses one application process, two database connections per
store, single-threaded numerical libraries, and swap. Upgrade only if measured
memory or CPU demand requires it.

The public website uses Nginx and a trusted Let's Encrypt IP-address certificate.
HTTP redirects to HTTPS, except for the certificate-validation path. A separate
website password protects the personal research workspace. Neither website
credentials nor database passwords belong in Git.

## Database behavior

Set `DATABASE_URL` to a PostgreSQL URL. Both `WorkspaceStore` and `CompanyStore`
then use PostgreSQL, in the `fieldnote_workspace` and `fieldnote_company` schemas.
Hosted deployments set `FIELDNOTE_REQUIRE_POSTGRES=true`, which prevents an
accidental return to SQLite when configuration is missing. Local offline use
without `DATABASE_URL` remains supported.

On the AWS server, PostgreSQL listens on `127.0.0.1:5432`; Uvicorn listens on
`127.0.0.1:8000`. Only Nginx is publicly reachable. The application uses a database
role without superuser, role-creation, or database-creation privileges. Local
loopback PostgreSQL traffic stays on the server. Remote RDS URLs, if used in the
future, require TLS with the bundled AWS CA and hostname verification.

Set `FIELDNOTE_ALLOWED_HOSTS` to the exact public website host plus local health
check hosts. Secrets are loaded from the root-readable `/etc/fieldnote.env` by
systemd, rather than being embedded in source code.

## Existing data

Prepare consistent source SQLite copies with SQLite's backup API before transfer.
The importer does not modify its SQLite source files:

```bash
python -m investment_assistant.migrate_postgres --root /opt/fieldnote/app
```

Run it with `DATABASE_URL` already set. Each store import uses a transaction,
preserves primary keys and company identities, verifies row counts, resets
generated-ID sequences, and records its source hash. Repeating an identical import
does nothing. Import into PostgreSQL containing application data is refused.
Expired writer leases are not transferred; interrupted running analysis jobs are
marked failed for review instead of being retried automatically.

Report files, investor-profile JSON, and research artifacts remain on the persistent
server disk. The migration preserves the existing artifact formats while replacing
the two SQLite databases used by the website.

## Operations

The project-local CLI profile is `fieldnote`. The wrapper keeps its temporary
login credentials under the Git-ignored `.cache/aws-setup` directory:

```powershell
.\scripts\aws.ps1 sts get-caller-identity
.\scripts\aws.ps1 login
.\scripts\aws.ps1 lightsail get-instance --instance-name fieldnote-web-v2
```

Use Systems Manager for administration after its agent is registered. The
`scripts/aws/remote.py` recovery helper obtains temporary AWS-issued SSH
credentials, temporarily permits only the administrator's current outbound IP,
and restores the prior web-only firewall in a `finally` block. It is intended for
explicitly authorized diagnosis and repair, not a permanent SSH rule. PostgreSQL
has no public firewall rule.

On the server:

```bash
systemctl status fieldnote nginx postgresql
journalctl -u fieldnote --since '10 minutes ago'
curl https://PUBLIC_STATIC_IP/healthz
sudo -u postgres psql fieldnote
systemctl list-timers fieldnote-cert-renew.timer fieldnote-backup.timer
```

`/healthz` checks both active databases and returns `database: postgresql`.
Application logs must not contain API keys, connection passwords, or report content.

The certificate-renewal timer checks twice daily because IP certificates are
short-lived. The database-backup timer keeps seven days of compressed SQL backups
in `/opt/fieldnote/backups`, readable by root only. These backups are on the same
server; recovery from loss of the entire server also requires an off-server copy
or a Lightsail snapshot. Neither a paid snapshot schedule nor a separate database
is enabled by these scripts.

## Validation

The normal suite runs offline. Real PostgreSQL integration tests use a disposable
database created under a local test administrator connection:

```powershell
$env:FIELDNOTE_TEST_DATABASE_URL='postgresql://TEST_USER:TEST_PASSWORD@127.0.0.1:55432/postgres?sslmode=disable'
python -m pytest tests/test_postgres.py
```

These tests cover saved workspace data, rollback, concurrent single-submission job
claims, company-directory search, dataset lineage, writer leases, provider-credit
limits, restart persistence, and safe SQLite import. They refuse non-local test
administrator hosts and delete only the disposable databases they create.

## EquitySift hosted sign-in

Every hosted user signs in by magic link. No email inherits the old workspace.
Back up PostgreSQL, profiles/accounts, the environment and proxy configuration.

Set EQUITYSIFT_LOGIN_ENABLED=true, EQUITYSIFT_MAGIC_ENABLED=true and
EQUITYSIFT_LOGIN_HOST=equitysift.online. Provide the v2 checkbox keys
EQUITYSIFT_RECAPTCHA_SITE_KEY and EQUITYSIFT_RECAPTCHA_SECRET_KEY, random
EQUITYSIFT_SESSION_SECRET (32 bytes or more) and RESEND_API_KEY via the
service environment. Disable click and open tracking in Resend.

Use one worker and trust only the loopback proxy. Overwrite X-Forwarded-For
with the peer IP, X-Forwarded-Proto with the scheme and X-EquitySift-Require-Login
with 1. Check application login locally before disabling Basic authentication
on the public site. Validate Nginx and verify protected pages redirect to
login. For rollback protect the site before restoring previous code.

All users receive the same limits. EQUITYSIFT_DAILY_REPORTS_PER_USER defaults
to 3 and EQUITYSIFT_DAILY_REPORTS_TOTAL defaults to 30. Both count new jobs,
including failures, per UTC day. Zero pauses generation. The server OpenAI
account pays for usage. Reports and notes are scoped by account.
