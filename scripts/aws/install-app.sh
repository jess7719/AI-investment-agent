#!/bin/bash
set -euo pipefail
exec > /var/log/fieldnote-install.log 2>&1
export DEBIAN_FRONTEND=noninteractive
for attempt in $(seq 1 120); do
  test -f /var/lib/fieldnote-bootstrap-complete && break
  sleep 5
done
test -f /var/lib/fieldnote-bootstrap-complete
umask 077
curl --fail --silent --show-error --retry 3 '__RELEASE_URL__' -o /root/fieldnote-release.tar.gz
tar -xzf /root/fieldnote-release.tar.gz -C /opt/fieldnote/app
python3 -m venv /opt/fieldnote/venv
/opt/fieldnote/venv/bin/pip install --no-cache-dir -e '/opt/fieldnote/app[web,company]'
chgrp -R fieldnote /opt/fieldnote/venv
chmod -R g+rX /opt/fieldnote/venv
/opt/fieldnote/venv/bin/python - <<'PY'
import json
from pathlib import Path
from dotenv import dotenv_values
environment = Path('/etc/fieldnote.env')
values = dict(dotenv_values(environment, interpolate=False))
for key, value in dotenv_values('/opt/fieldnote/app/runtime.env', interpolate=False).items():
    if value is not None and key not in {'DATABASE_URL', 'FIELDNOTE_REQUIRE_POSTGRES'}:
        values[key] = value
values.update(FIELDNOTE_ALLOWED_HOSTS='__APP_IP__,localhost,127.0.0.1',
              FIELDNOTE_REQUIRE_POSTGRES='true', FIELDNOTE_DB_POOL_SIZE='2',
              OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1')
environment.write_text(''.join(key+'='+json.dumps(value)+'\n' for key,value in values.items()))
environment.chmod(0o600)
Path('/opt/fieldnote/app/runtime.env').unlink()
PY
/opt/fieldnote/venv/bin/python - <<'PY'
import os
from pathlib import Path
from dotenv import dotenv_values
os.environ.update(dotenv_values('/etc/fieldnote.env', interpolate=False))
from investment_assistant.migrate_postgres import migrate
print(migrate(Path('/opt/fieldnote/app')))
PY
chown -R fieldnote:fieldnote /opt/fieldnote/app
chown root:root /opt/fieldnote/backups
chmod 700 /opt/fieldnote/backups

cat > /etc/systemd/system/fieldnote.service <<'UNIT'
[Unit]
Description=Fieldnote investment research application
After=network.target postgresql.service
Requires=postgresql.service
[Service]
Type=simple
User=fieldnote
Group=fieldnote
WorkingDirectory=/opt/fieldnote/app
EnvironmentFile=/etc/fieldnote.env
ExecStart=/opt/fieldnote/venv/bin/uvicorn investment_assistant.web.app:create_app --factory --host 127.0.0.1 --port 8000 --workers 1 --proxy-headers --forwarded-allow-ips 127.0.0.1
Restart=on-failure
RestartSec=5
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=true
ProtectSystem=full
TimeoutStopSec=40
[Install]
WantedBy=multi-user.target
UNIT

install -d -m 755 /var/www/letsencrypt
printf '%s\n' '__WEBSITE_PASSWORD__' | htpasswd -iBc /etc/nginx/fieldnote.htpasswd fieldnote >/dev/null
chown root:www-data /etc/nginx/fieldnote.htpasswd
chmod 640 /etc/nginx/fieldnote.htpasswd
cat > /etc/nginx/sites-available/fieldnote <<'NGINX'
server {
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name __APP_IP__;
    location /.well-known/acme-challenge/ { root /var/www/letsencrypt; }
    location / { return 301 https://__APP_IP__$request_uri; }
}
NGINX
rm -f /etc/nginx/sites-enabled/default
ln -sfn /etc/nginx/sites-available/fieldnote /etc/nginx/sites-enabled/fieldnote
nginx -t
systemctl reload nginx
python3 -m venv /opt/certbot
/opt/certbot/bin/pip install --no-cache-dir 'certbot>=5.4,<6'
/opt/certbot/bin/certbot certonly --non-interactive --agree-tos --register-unsafely-without-email \
  --preferred-profile shortlived --webroot --webroot-path /var/www/letsencrypt \
  --ip-address __APP_IP__ --cert-name fieldnote-ip
cat >> /etc/nginx/sites-available/fieldnote <<'NGINX'
server {
    listen 443 ssl;
    listen [::]:443 ssl;
    server_name __APP_IP__;
    ssl_certificate /etc/letsencrypt/live/fieldnote-ip/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/fieldnote-ip/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    client_max_body_size 64k;
    auth_basic "Fieldnote private workspace";
    auth_basic_user_file /etc/nginx/fieldnote.htpasswd;
    location = /healthz {
        auth_basic off;
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_hide_header Set-Cookie;
    }
    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 180s;
    }
}
NGINX
nginx -t
systemctl daemon-reload
systemctl enable --now fieldnote
systemctl reload nginx
ready=0
for attempt in $(seq 1 60); do
  if curl --fail --silent --max-time 5 -H 'Host: __APP_IP__' http://127.0.0.1:8000/healthz >/dev/null; then
    ready=1
    break
  fi
  sleep 2
done
test "$ready" -eq 1

cat > /etc/systemd/system/fieldnote-cert-renew.service <<'UNIT'
[Unit]
Description=Renew Fieldnote static IP HTTPS certificate
[Service]
Type=oneshot
ExecStart=/opt/certbot/bin/certbot renew --quiet --deploy-hook "systemctl reload nginx"
UNIT
cat > /etc/systemd/system/fieldnote-cert-renew.timer <<'UNIT'
[Unit]
Description=Check Fieldnote HTTPS renewal twice daily
[Timer]
OnCalendar=*-*-* 00,12:00:00 UTC
RandomizedDelaySec=1h
Persistent=true
[Install]
WantedBy=timers.target
UNIT
cat > /usr/local/sbin/fieldnote-backup <<'BACKUP'
#!/bin/bash
set -euo pipefail
umask 077
destination=/opt/fieldnote/backups/fieldnote-$(date -u +%Y%m%dT%H%M%SZ).sql.gz
runuser -u postgres -- pg_dump fieldnote | gzip > "$destination"
gzip -t "$destination"
find /opt/fieldnote/backups -name 'fieldnote-*.sql.gz' -mtime +7 -delete
BACKUP
chmod 700 /usr/local/sbin/fieldnote-backup
cat > /etc/systemd/system/fieldnote-backup.service <<'UNIT'
[Unit]
Description=Create private Fieldnote PostgreSQL backup
[Service]
Type=oneshot
ExecStart=/usr/local/sbin/fieldnote-backup
UNIT
cat > /etc/systemd/system/fieldnote-backup.timer <<'UNIT'
[Unit]
Description=Daily Fieldnote PostgreSQL backup
[Timer]
OnCalendar=*-*-* 03:17:00 UTC
RandomizedDelaySec=15m
Persistent=true
[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable --now fieldnote-cert-renew.timer fieldnote-backup.timer
/usr/local/sbin/fieldnote-backup
touch /var/lib/fieldnote-install-complete
echo 'Fieldnote installation complete.'
