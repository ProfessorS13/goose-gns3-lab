"""Prepare GNS3 package changes as the unprivileged owner of its virtualenv."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from importlib.metadata import version


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("source", type=Path)
    p.add_argument("origin")
    p.add_argument("--install", action="store_true")
    args = p.parse_args()
    if os.geteuid() == 0:
        p.error("Run through install_services.py as the GNS3 service account")
    if version("gns3-server") != "2.2.61":
        p.error("Expected GNS3 2.2.61 in the service virtualenv")
    from gns3server import web
    from jsonschema import Draft202012Validator

    Draft202012Validator.check_schema({"type": "object"})
    sys.path.insert(0, str(args.source / "scripts"))
    from install_gns3_web_assets import install as render
    from install_gns3_web_ingress import atomic_write, installation_files

    package = Path(web.__file__).resolve().parent
    static = package.parent / "static" / "web-ui"
    targets = installation_files(package, args.source / "tools/gns3_web_ingress.py", args.origin, 8089)
    index = static / "index.html"
    saved = static / "index.html.before-goose-cascade"
    if any(path.is_symlink() for path in (static, index, saved)):
        p.error("Unexpected symlink in the GNS3 Web installation")
    original = saved.read_bytes() if saved.exists() else index.read_bytes()
    if b"gns3-lab-panel.js" in original:
        p.error("Another panel is already embedded in this GNS3 Web installation")
    targets.append((saved, original, 0o644))
    with tempfile.TemporaryDirectory() as work:
        staging = Path(work)
        (staging / "assets").symlink_to(args.source / "assets", target_is_directory=True)
        pages = staging / "web-ui"
        pages.mkdir()
        (pages / "index.html").write_bytes(original)
        render(pages, staging)
        targets.extend((static / page.name, page.read_bytes(), 0o644) for page in sorted(pages.iterdir()))
    for path, data, _mode in targets:
        if not os.access(path.parent, os.W_OK):
            p.error(f"GNS3 installation is not writable by its service owner: {path.parent}")
        if path.is_symlink() or path.exists() and not path.is_file():
            p.error(f"Unexpected installation target: {path}")
        if (
            path.exists()
            and path.read_bytes() != data
            and path.name != "web_server.py"
            and not (path == index and path.read_bytes() == original)
        ):
            p.error(f"Existing GNS3 extension or asset differs: {path}")
    cloud = [sys.executable, "-I", "-B", str(args.source / "scripts/enable-gns3-tap-append.py")]
    cloud_status = subprocess.check_output([*cloud, "--check"], text=True).strip()
    changed = cloud_status != "GNS3_TAP_EDIT_ENABLED" or any(
        not path.exists() or path.read_bytes() != data for path, data, _mode in targets
    )
    if args.install and changed:
        subprocess.run(cloud, check=True, stdout=sys.stderr)
        for path, data, mode in targets:
            atomic_write(path, data, mode)
    print(json.dumps({"changed": changed, "gns3_version": version("gns3-server"), "web_root": str(static)}))


if __name__ == "__main__":
    main()
