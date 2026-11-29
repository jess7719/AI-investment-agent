#!/bin/bash
# Filled with a one-use Systems Manager activation by the local deployment script.
set -euo pipefail
exec > /var/log/fieldnote-bootstrap.log 2>&1
export DEBIAN_FRONTEND=noninteractive

if ! swapon --show | grep -q /swapfile; then
  fallocate -l 2G /swapfile
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# Ubuntu Lightsail already has the snap agent; do not install a conflicting deb.
# Register management before package updates so installation failures are observable.
if test -x /snap/amazon-ssm-agent/current/amazon-ssm-agent; then
  systemctl stop snap.amazon-ssm-agent.amazon-ssm-agent.service
  /snap/amazon-ssm-agent/current/amazon-ssm-agent -register -code '__ACTIVATION_CODE__' -id '__ACTIVATION_ID__' -region eu-north-1
  systemctl enable --now snap.amazon-ssm-agent.amazon-ssm-agent.service
else
  curl --fail --silent --show-error --retry 3 --max-time 120 https://s3.eu-north-1.amazonaws.com/amazon-ssm-eu-north-1/latest/debian_amd64/amazon-ssm-agent.deb -o /tmp/amazon-ssm-agent.deb
  dpkg -i /tmp/amazon-ssm-agent.deb
  systemctl stop amazon-ssm-agent
  /usr/bin/amazon-ssm-agent -register -code '__ACTIVATION_CODE__' -id '__ACTIVATION_ID__' -region eu-north-1
  systemctl enable --now amazon-ssm-agent
fi
apt-get -o DPkg::Lock::Timeout=300 update -q
apt-get -o DPkg::Lock::Timeout=300 install -y -q python3-venv python3-dev postgresql nginx git curl ca-certificates openssl apache2-utils

# PostgreSQL has no public listener. The web service uses a separate unprivileged role.
PG_CONF=$(find /etc/postgresql -name postgresql.conf | head -1)
cat >> "$PG_CONF" <<'PGCONF'
listen_addresses = '127.0.0.1'
shared_buffers = '32MB'
max_connections = 20
work_mem = '2MB'
maintenance_work_mem = '16MB'
password_encryption = 'scram-sha-256'
PGCONF
systemctl restart postgresql
id fieldnote >/dev/null 2>&1 || useradd --system --create-home --home-dir /opt/fieldnote --shell /usr/sbin/nologin fieldnote
install -d -m 750 -o fieldnote -g fieldnote /opt/fieldnote/app /opt/fieldnote/backups
DB_PASSWORD=$(openssl rand -hex 32)
sudo -u postgres psql -v ON_ERROR_STOP=1 <<SQL
CREATE ROLE fieldnote LOGIN PASSWORD '$DB_PASSWORD' NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE DATABASE fieldnote OWNER fieldnote;
REVOKE ALL ON DATABASE fieldnote FROM PUBLIC;
GRANT CONNECT ON DATABASE fieldnote TO fieldnote;
SQL
umask 077
printf 'DATABASE_URL=postgresql://fieldnote:%s@127.0.0.1:5432/fieldnote?sslmode=disable\nFIELDNOTE_REQUIRE_POSTGRES=true\nFIELDNOTE_DB_POOL_SIZE=2\nOPENBLAS_NUM_THREADS=1\nOMP_NUM_THREADS=1\n' "$DB_PASSWORD" > /etc/fieldnote.env
unset DB_PASSWORD

systemctl enable --now postgresql nginx
touch /var/lib/fieldnote-bootstrap-complete
