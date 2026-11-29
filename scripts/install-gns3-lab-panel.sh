#!/bin/sh
# Run on GNS3 VM Dev after installing the files under /opt/gns3-lab-panel.
set -eu
root=/opt/gns3-lab-panel
web=/home/gns3/.venv/gns3server-venv/lib/python3.14/site-packages/gns3server/static/web-ui
python=/home/gns3/.venv/gns3server-venv/bin/python
test -f "$web/index.html"
"$python" -B -c 'from jsonschema import Draft202012Validator'
install -m 644 "$root/assets/panel/panel.js" "$web/gns3-lab-panel.js"
cat "$root/assets/panel/panel.css" "$root/assets/offline-review.css" > "$web/gns3-lab-panel.css"
if ! test -f "$root/original-index.html"; then
    install -m 644 "$web/index.html" "$root/original-index.html"
fi
"$python" -B - "$web/index.html" <<'PY'
from pathlib import Path
from hashlib import sha256
import re
import sys

page = Path(sys.argv[1])
html = page.read_text(encoding="utf-8")
if html.count("</body>") != 1:
    raise ValueError("Unexpected GNS3 Web UI index.html")
for asset, attribute, tag in (("gns3-lab-panel.css", "href", '<link rel="stylesheet" href="{}">'),
                              ("gns3-lab-panel.js", "src", '<script defer src="{}"></script>')):
    route = "/static/web-ui/" + asset
    revision = sha256((page.parent / asset).read_bytes()).hexdigest()[:12]
    link = route + "?v=" + revision
    html, replaced = re.subn(fr'{attribute}="{re.escape(route)}(?:\?[^\"]*)?"', f'{attribute}="{link}"', html)
    if not replaced:
        html = html.replace("</body>", tag.format(link) + "</body>")
page.write_text(html, encoding="utf-8")
PY
install -m 644 "$root/scripts/gns3-lab-panel.service" /etc/systemd/system/gns3-lab-panel.service
systemctl daemon-reload
systemctl enable --now gns3-lab-panel
systemctl restart gns3-lab-panel
