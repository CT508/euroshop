#!/usr/bin/env bash
# Henter nyeste kode fra GitHub, tester den og genstarter webserveren.
#     bash /opt/euroshop/deploy/update.sh
set -euo pipefail

APP_DIR="/opt/euroshop"
cd "$APP_DIR"

echo "==> Henter nyeste version"
if [[ -f /root/.ssh/euroshop_deploy ]]; then
  GIT_SSH_COMMAND="ssh -i /root/.ssh/euroshop_deploy -o StrictHostKeyChecking=accept-new" git pull --ff-only
else
  git pull --ff-only
fi

echo "==> Tester"
python3 -m unittest discover -s tests -t . >/tmp/euroshop-tests.log 2>&1 \
  || { echo "Tests fejlede – den gamle version kører videre. Se /tmp/euroshop-tests.log" >&2;
       git reset --hard ORIG_HEAD; exit 1; }

echo "==> Opgraderer database og genstarter"
sudo -u euroshop env $(grep -v '^#' /etc/euroshop.env | xargs) \
  python3 -c "import sys; sys.path.insert(0, '$APP_DIR'); from euroshop import db; db.connect().close()"
systemctl restart euroshop-web.service
sleep 1
systemctl is-active --quiet euroshop-web.service && echo "Opdateret og kører: $(git log -1 --oneline)"
