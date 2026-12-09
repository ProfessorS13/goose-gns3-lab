"""Install the GOOSE Lab UI once in the bundled GNS3 Web application."""
import argparse
from hashlib import sha256
import os
from pathlib import Path
import re
import tempfile

STAND_COMPONENTS = {
    ".js": ("components", "live", "stand-topology", "stand-network", "stand-objects", "stand-map", "stand"),
    ".css": ("components", "live", "stand-network", "stand-objects", "stand"),
}


def publish(path, data):
    if path.exists() and path.read_bytes() == data:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as staged:
        staged.write(data)
    temp = Path(staged.name)
    try:
        temp.chmod(0o644)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def install(web, root):
    index = web / "index.html"
    original = index.read_text(encoding="utf-8")
    if original.count("</body>") != 1:
        raise ValueError(f"Unexpected GNS3 Web entry point: {index}")
    assets = root / "assets"
    tags = []
    content = original
    for name in ("panel.css", "application.css", "application.js", "panel.js"):
        payload = (assets / "panel" / name).read_bytes()
        if name in {"panel.js", "panel.css"}:
            suffix = Path(name).suffix
            components = [(assets / "panel" / (part + suffix)).read_bytes() for part in STAND_COMPONENTS[suffix]]
            payload = b"\n".join([*components, payload])
        if name == "panel.css":
            payload += b"\n" + (assets / "offline-review.css").read_bytes()
        filename = "gns3-lab-" + name
        url = "/static/web-ui/" + filename
        revision = sha256(payload).hexdigest()[:12]
        publish(web / filename, payload)
        if name.endswith(".css"):
            pattern = rf'<link\b[^>]*\bhref="{re.escape(url)}(?:\?[^"]*)?"[^>]*>'
            tags.append(f'<link rel="stylesheet" href="{url}?v={revision}">')
        else:
            pattern = rf'<script\b[^>]*\bsrc="{re.escape(url)}(?:\?[^"]*)?"[^>]*></script>'
            tags.append(f'<script defer src="{url}?v={revision}" data-panel-api="/goose-lab"></script>')
        content = re.sub(pattern, "", content)
    if not (root / "original-index.html").exists():
        publish(root / "original-index.html", index.read_bytes())
    publish(index, content.replace("</body>", "".join(tags) + "</body>").encode("utf-8"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--web-root", type=Path, required=True)
    parser.add_argument("--root", type=Path, default=Path("/opt/gns3-lab-panel"))
    args = parser.parse_args()
    install(args.web_root, args.root)
