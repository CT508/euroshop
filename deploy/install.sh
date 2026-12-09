#!/usr/bin/env bash
# Euroshop – installation på en frisk Ubuntu-server (24.04 / 26.04).
#
# Køres som root fra den klonede mappe:
#     bash /opt/euroshop/deploy/install.sh
#
# Valgfrit:
#     DOMAIN=priser.ditdomæne.dk EMAIL=dig@firma.dk bash /opt/euroshop/deploy/install.sh
#     ADMIN_PASSWORD=ditkodeord bash /opt/euroshop/deploy/install.sh   (ellers genereres et)
# Uden DOMAIN bruges <ip>.sslip.io, så siden får HTTPS uden eget domæne.
#
# Scriptet kan køres igen (fx efter opdatering) uden at ødelægge data.

set -euo pipefail

INSTALL_LOG="/var/log/euroshop-install.log"

# Går noget galt, vises fejlen på http://<server-ip>/ så den kan læses uden at logge ind.
on_error() {
  local line=$1 code=$2
  mkdir -p /var/www/html
  {
    echo "<!DOCTYPE html><meta charset='utf-8'><title>Euroshop-installation fejlede</title>"
    echo "<h1>Euroshop-installationen fejlede</h1>"
    echo "<p>Linje $line i install.sh, fejlkode $code, $(date '+%Y-%m-%d %H:%M')</p>"
    echo "<p>Python: $(python3 --version 2>&1) · $(. /etc/os-release; echo "$PRETTY_NAME")</p><pre>"
    tail -n 200 "$INSTALL_LOG" /tmp/euroshop-tests.log 2>/dev/null | sed 's/&/\&amp;/g; s/</\&lt;/g'
    echo "</pre>"
  } > /var/www/html/index.html
  chmod 644 /var/www/html/index.html
}
trap 'on_error $LINENO $?' ERR

APP_DIR="/opt/euroshop"
DATA_DIR="/var/lib/euroshop"
BACKUP_DIR="/var/backups/euroshop"
ENV_FILE="/etc/euroshop.env"
APP_USER="euroshop"

if [[ $EUID -ne 0 ]]; then
  echo "Kør scriptet som root." >&2
  exit 1
fi

IP="$(hostname -I | awk '{print $1}')"
HOST="${DOMAIN:-${IP}.sslip.io}"

echo "==> Installerer pakker"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q python3 python3-lxml nginx certbot python3-certbot-nginx sqlite3 ufw git

echo "==> Tidszone: Europe/Copenhagen (natkørslen kører 02:30 dansk tid)"
timedatectl set-timezone Europe/Copenhagen || true

echo "==> Bruger og mapper"
id -u "$APP_USER" >/dev/null 2>&1 || useradd --system --home "$DATA_DIR" --shell /usr/sbin/nologin "$APP_USER"
mkdir -p "$DATA_DIR" "$BACKUP_DIR"
chown -R "$APP_USER:$APP_USER" "$DATA_DIR" "$BACKUP_DIR"
chmod 750 "$DATA_DIR" "$BACKUP_DIR"

NEW_PASSWORD=""
if [[ ! -f "$ENV_FILE" ]]; then
  echo "==> Opretter $ENV_FILE med nyt admin-kodeord"
  NEW_PASSWORD="${ADMIN_PASSWORD:-$(openssl rand -base64 18 | tr -d '/+=' | cut -c1-20)}"
  cat > "$ENV_FILE" <<EOF
EUROSHOP_DB=$DATA_DIR/euroshop.db
EUROSHOP_ADMIN_PASSWORD=$NEW_PASSWORD
EUROSHOP_QUIET=1
PYTHONUNBUFFERED=1
EOF
  chmod 640 "$ENV_FILE"
  chown root:"$APP_USER" "$ENV_FILE"
fi

echo "==> Tester koden ($(python3 --version))"
TESTS_OK=1
if ! (cd "$APP_DIR" && python3 -m unittest discover -s tests -t . >/tmp/euroshop-tests.log 2>&1); then
  TESTS_OK=0
  echo "ADVARSEL: nogle tests fejlede – installationen fortsætter. Uddrag:"
  grep -E "^(FAIL|ERROR|[A-Za-z]*Error)" /tmp/euroshop-tests.log | head -20 || true
fi

echo "==> Opretter/opgraderer databasen"
sudo -u "$APP_USER" env $(grep -v '^#' "$ENV_FILE" | xargs) \
  python3 -c "import sys; sys.path.insert(0, '$APP_DIR'); from euroshop import db; db.connect().close()"

echo "==> systemd: webserver, natkørsel og backup"
cat > /etc/systemd/system/euroshop-web.service <<EOF
[Unit]
Description=Euroshop webserver
After=network-online.target
Wants=network-online.target

[Service]
User=$APP_USER
WorkingDirectory=$APP_DIR
EnvironmentFile=$ENV_FILE
ExecStart=/usr/bin/python3 -m euroshop serve --host 127.0.0.1 --port 8000
Restart=always
RestartSec=3
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=$DATA_DIR

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/euroshop-nightly.service <<EOF
[Unit]
Description=Euroshop natkørsel (ECB-kurser + alle feeds)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=$APP_USER
WorkingDirectory=$APP_DIR
EnvironmentFile=$ENV_FILE
ExecStart=/usr/bin/python3 -m euroshop nightly
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=$DATA_DIR
EOF

cat > /etc/systemd/system/euroshop-nightly.timer <<EOF
[Unit]
Description=Kør Euroshop natkørsel kl. 02:30

[Timer]
OnCalendar=*-*-* 02:30:00
Persistent=true

[Install]
WantedBy=timers.target
EOF

cat > /etc/systemd/system/euroshop-backup.service <<EOF
[Unit]
Description=Euroshop daglig databasebackup

[Service]
Type=oneshot
User=$APP_USER
ExecStart=/bin/sh -c 'sqlite3 $DATA_DIR/euroshop.db ".backup $BACKUP_DIR/euroshop-\$(date +%%Y%%m%%d).db" && find $BACKUP_DIR -name "euroshop-*.db" -mtime +14 -delete'
EOF

cat > /etc/systemd/system/euroshop-backup.timer <<EOF
[Unit]
Description=Daglig Euroshop-backup kl. 04:00

[Timer]
OnCalendar=*-*-* 04:00:00
Persistent=true

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now euroshop-web.service euroshop-nightly.timer euroshop-backup.timer
systemctl restart euroshop-web.service

echo "==> nginx for $HOST"
cat > /etc/nginx/sites-available/euroshop <<EOF
server {
    listen 80;
    listen [::]:80;
    server_name $HOST $IP;

    client_max_body_size 2g;          # store feed-uploads
    proxy_read_timeout 600s;          # import af store feeds via admin
    proxy_send_timeout 600s;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
    }
}
EOF
ln -sf /etc/nginx/sites-available/euroshop /etc/nginx/sites-enabled/euroshop
rm -f /etc/nginx/sites-enabled/default /var/www/html/index.html
nginx -t
systemctl reload nginx

echo "==> Firewall (SSH, HTTP, HTTPS)"
ufw allow OpenSSH >/dev/null
ufw allow 'Nginx Full' >/dev/null
ufw --force enable >/dev/null

echo "==> HTTPS-certifikat (Let's Encrypt)"
SCHEME="http"
if [[ -n "${EMAIL:-}" ]]; then
  CERT_MAIL=(-m "$EMAIL")
else
  CERT_MAIL=(--register-unsafely-without-email)
fi
if certbot --nginx -d "$HOST" --non-interactive --agree-tos "${CERT_MAIL[@]}" --redirect; then
  SCHEME="https"
else
  echo "ADVARSEL: HTTPS kunne ikke sættes op nu – siden kører på http indtil videre."
fi

sleep 1
if curl -fsS -o /dev/null "http://127.0.0.1:8000/"; then
  STATUS="kører"
else
  STATUS="SVARER IKKE – se: journalctl -u euroshop-web -n 50"
fi

echo
echo "=================================================================="
echo " Euroshop er installeret ($STATUS)"
echo
echo " Hjemmeside:  $SCHEME://$HOST/"
echo " Admin:       $SCHEME://$HOST/admin/shops"
echo " Brugernavn:  admin"
if [[ -n "$NEW_PASSWORD" ]]; then
  echo " Kodeord:     $NEW_PASSWORD"
  echo "              (gem det nu – det står også i $ENV_FILE)"
else
  echo " Kodeord:     uændret (står i $ENV_FILE)"
fi
echo
echo " Natkørsel:   hver nat kl. 02:30   (systemctl list-timers euroshop*)"
echo " Backup:      hver nat kl. 04:00 i $BACKUP_DIR (14 dage gemmes)"
echo " Opdatering:  bash $APP_DIR/deploy/update.sh"
[[ $TESTS_OK -eq 1 ]] || echo " ADVARSEL:    nogle tests fejlede – se /tmp/euroshop-tests.log"
echo "=================================================================="
