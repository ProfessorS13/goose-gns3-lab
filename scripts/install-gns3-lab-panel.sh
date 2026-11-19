#!/bin/sh
# Run on GNS3 VM Dev after installing the files under /opt/gns3-lab-panel.
set -eu
root=/opt/gns3-lab-panel
web=/home/gns3/.venv/gns3server-venv/lib/python3.14/site-packages/gns3server/static/web-ui
python=/home/gns3/.venv/gns3server-venv/bin/python
test -f "$web/index.html"
"$python" -B -c 'from jsonschema import Draft202012Validator'
install -m 644 "$root/assets/panel/panel.js" "$web/gns3-lab-panel.js"
install -m 644 "$root/assets/panel/panel.css" "$web/gns3-lab-panel.css"
if ! test -f "$root/original-index.html"; then
    install -m 644 "$web/index.html" "$root/original-index.html"
fi
"$python" -B - "$web/index.html" <<'PY'
from pathlib import Path
import sys

page = Path(sys.argv[1])
html = page.read_text(encoding="utf-8")
if 'src="/static/web-ui/gns3-lab-panel.js"' not in html:
    if html.count("</body>") != 1:
        raise ValueError("Unexpected GNS3 Web UI index.html")
    assets = (
        '<link rel="stylesheet" href="/static/web-ui/gns3-lab-panel.css">'
        '<script defer src="/static/web-ui/gns3-lab-panel.js"></script>'
    )
    page.write_text(html.replace("</body>", assets + "</body>"), encoding="utf-8")
PY
install -m 644 "$root/scripts/gns3-lab-panel.service" /etc/systemd/system/gns3-lab-panel.service
systemctl daemon-reload
systemctl enable --now gns3-lab-panel
systemctl restart gns3-lab-panel
