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

## EquitySift browser sign-in

The hosted login uses Google reCAPTCHA v2 Checkbox and the existing Nginx
password file. The application's local workflow continues to start without
hosted sign-in enabled. The research workspace shares saved reports, profiles,
and other data across routes. Keep those routes behind the workspace login.
Only health checks and packaged static files are outside the hosted login.

1. Verify DNS, HTTPS, the allowed hosts, the running release, and the effective
   Nginx configuration on the existing Lightsail instance. Save root-only copies
   of the active Nginx configuration and environment file and record the running
   code revision. Keep the existing password file, database, and report paths.
2. Register **reCAPTCHA v2 / “I'm not a robot” Checkbox** for
   `equitysift.online`. Add the following to the existing root-only
   `/etc/fieldnote.env` through a secure server session:

   ```dotenv
   EQUITYSIFT_LOGIN_HOST=equitysift.online
   EQUITYSIFT_RECAPTCHA_SITE_KEY=<Google site key>
   EQUITYSIFT_RECAPTCHA_SECRET_KEY=<Google secret key>
   EQUITYSIFT_SESSION_SECRET=<random secret of at least 32 characters>
   EQUITYSIFT_LOGIN_ENABLED=true
   ```

   Generate the session secret with a cryptographically secure generator, such
   as `openssl rand -hex 32`, inside the secure server session. Never paste
   either secret into Git or tickets. Add the domain to the existing
   `FIELDNOTE_ALLOWED_HOSTS` list if needed, preserving existing entries.
3. Install the new code and web dependencies into the existing release setup.
   Install `scripts/aws/equitysift-password-verifier.conf` at the Nginx
   `http` level and create its marker file
   `/var/www/equitysift-auth/verified.txt` with a plain `ok` line, readable by
   Nginx. Keep port 8001 bound to loopback. From the server, check that a request
   without credentials returns 401 and that the existing username and password
   return 200. Restart the application and check its `/healthz` response.
   The standard fresh-instance installer is unnecessary for this update.
4. In every existing Nginx HTTPS server that proxies the workspace, set
   `auth_basic off;` after the hosted login is ready. In each workspace proxy
   location overwrite, rather than append, the headers below. Keep the
   existing proxy destination, host forwarding, timeouts, and TLS settings.

   ```nginx
   proxy_set_header X-EquitySift-Require-Login 1;
   proxy_set_header X-Forwarded-For $remote_addr;
   proxy_set_header X-Forwarded-Proto $scheme;
   ```

   Uvicorn must keep trusting only the loopback proxy. If Cloudflare proxies
   requests, first configure Nginx real-IP handling with the current Cloudflare
   source CIDRs and `CF-Connecting-IP` for those sources only. Never use a
   browser-supplied forwarded IP directly. Until the proxy path is verified,
   stick with the peer address. Login attempts are capped at 45 per minute per
   resulting client address, in the existing single worker. If Cloudflare
   caching is enabled, exempt workspace HTML and login from custom cache rules.
5. Run `nginx -t` before reloading. Verify HTTPS, a protected deep link, the
   checkbox, a missing-token POST, a real sign-in with an authorized account,
   and an ordinary static asset in a fresh browser. Check that no protected
   page is reachable using the old Basic Authorization header alone. Rotate
   `EQUITYSIFT_SESSION_SECRET` and restart when existing sessions need
   invalidating, including after a credential rotation.

To roll back, restore the prior Nginx config with Basic Auth first, run
`nginx -t`, and reload. Then restore the prior app release and environment
and restart `fieldnote`. Verify HTTPS, the original Basic Auth prompt, and
`/healthz`. There are no schema changes or account migrations to revert.

### Private email accounts

Apply the hosted sign-in setup above first. Keep the original password
verifier for the operator. In the service environment set RESEND_API_KEY
to a sending-only key for equitysift.online and EQUITYSIFT_MAGIC_ENABLED=true.
Disable click and open tracking in Resend. Use HTTPS on equitysift.online.
Restart fieldnote and test with two separate mailboxes, including sign-out,
replay rejection and isolation of onboarding and saved companies. Check the
message headers for SPF, DKIM and DMARC and verify inbox placement separately.

This feature adds email_accounts, private_items, login_links and login_requests
in the workspace database. The original workspace stays separate. Back up
profiles/accounts alongside PostgreSQL. The email hash links returning users
to a stable account. All verified mailboxes can register. AI reports use the server's OpenAI account after user confirmation.
No customer payments are collected. Email accounts default to 3 new jobs per
user and 30 combined per UTC day. Configure EQUITYSIFT_DAILY_REPORTS_PER_USER
and EQUITYSIFT_DAILY_REPORTS_TOTAL as nonnegative integers. Zero pauses
generation for email accounts. Limits count requests including failures,
not currency. Operator jobs use the original separate workflow. To suspend email access set EQUITYSIFT_MAGIC_ENABLED=false
and restart. Retain the new tables and account directories during rollback.
