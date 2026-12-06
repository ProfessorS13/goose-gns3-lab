#!/bin/sh
# Run on GNS3 VM Dev after installing the files under /opt/gns3-lab-panel.
set -eu
root=/opt/gns3-lab-panel
web=/home/gns3/.venv/gns3server-venv/lib/python3.14/site-packages/gns3server/static/web-ui
python=/home/gns3/.venv/gns3server-venv/bin/python
test -f "$web/index.html"
"$python" -B -c 'from jsonschema import Draft202012Validator'
# Keep the operator's configured public origin consistent with the panel service.
origin=${GOOSE_WEB_ORIGIN:-http://127.0.0.1:3081}
port=${GOOSE_PANEL_PORT:-8089}
"$python" -B "$root/scripts/install_gns3_web_ingress.py" --web-dir "$web/../../web" --origin "$origin" --port "$port"
"$python" -B "$root/scripts/install_gns3_web_assets.py" --web-root "$web" --root "$root"
install -m 644 "$root/scripts/gns3-lab-panel.service" /etc/systemd/system/gns3-lab-panel.service
systemctl daemon-reload
systemctl enable --now gns3-lab-panel
systemctl restart gns3-lab-panel
