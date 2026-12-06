#!/usr/bin/env python3
"""Install the GOOSE Lab routes in the GNS3 2.2.61 virtual environment."""

import argparse
import hashlib
import json
import os
import re
import stat
import tempfile
from importlib.metadata import version
from pathlib import Path
from urllib.parse import urlsplit


ORIGINAL_SHA256 = "d871509e22f9b3fd50b968943b1fc39362a92138d3a683220cb1c5088d225ff3"
ANCHOR = b"        for method, route, handler in Route.get_routes():\n"
HOOK = (b"        from .gns3_web_ingress import register_goose_lab\n"
        b"        register_goose_lab(self._app)\n")


def atomic_write(path, data, mode=0o644):
    if path.is_symlink() or path.exists() and not path.is_file():
        raise ValueError(f"Unexpected installation target: {path}")
    if path.exists() and path.read_bytes() == data:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + ".", delete=False) as output:
        temporary = Path(output.name)
    try:
        temporary.write_bytes(data)
        temporary.chmod(mode)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def installation_files(web_dir, source, origin, port):
    public = urlsplit(origin)
    if (public.scheme not in {"http", "https"} or not public.hostname
            or public.username is not None or public.password is not None
            or origin != f"{public.scheme}://{public.netloc}"
            or not re.fullmatch(r"[a-zA-Z0-9.\[\]:-]+", public.netloc)
            or public.port == 0 or not 1 <= port <= 65535):
        raise ValueError("Provide a public HTTP(S) origin and a valid local service port")
    server = web_dir / "web_server.py"
    if server.is_symlink():
        raise ValueError(f"Unexpected installation target: {server}")
    installed = server.read_bytes()
    original = installed.replace(HOOK + ANCHOR, ANCHOR)
    if original.count(ANCHOR) != 1 or hashlib.sha256(original).hexdigest() != ORIGINAL_SHA256:
        raise ValueError("web_server.py differs from the verified GNS3 2.2.61 file")
    patched = original.replace(ANCHOR, HOOK + ANCHOR)
    if installed not in (original, patched):
        raise ValueError("Unrecognized GOOSE Lab hook in web_server.py")

    module = source.read_bytes()
    compile(module, str(source), "exec")
    compile(patched, str(server), "exec")
    backup = web_dir / "web_server.py.before-goose-lab"
    if backup.exists() and (backup.is_symlink() or backup.read_bytes() != original):
        raise ValueError(f"Existing backup differs from the verified GNS3 file: {backup}")
    server_mode = stat.S_IMODE(server.stat().st_mode)
    settings = json.dumps({"origin": origin, "port": port}, indent=2) + "\n"
    return [(backup, original, server_mode), (web_dir / "gns3_web_ingress.py", module, 0o644),
            (web_dir / "goose_lab_ingress.json", settings.encode("utf-8"), 0o644), (server, patched, server_mode)]


def install(web_dir, source, origin, port):
    for path, data, mode in installation_files(web_dir, source, origin, port):
        atomic_write(path, data, mode)
    print(f"Installed GOOSE Lab routes for {origin} in {web_dir}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", required=True, help="Public origin of this bundled GNS3 Web")
    parser.add_argument("--port", type=int, default=8089, help="Loopback port of the GOOSE Lab service")
    parser.add_argument("--web-dir", type=Path, help="gns3server/web directory in the GNS3 virtual environment")
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1] / "tools/gns3_web_ingress.py")
    args = parser.parse_args()
    if version("gns3-server") != "2.2.61":
        parser.error("Use the Python interpreter of the GNS3 2.2.61 installation")
    if args.web_dir is None:
        import gns3server.web
        args.web_dir = Path(gns3server.web.__file__).resolve().parent
    install(args.web_dir, args.source, args.origin, args.port)


if __name__ == "__main__":
    main()
