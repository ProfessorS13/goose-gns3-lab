"""Enable live TAP updates on compatible GNS3 Web 2.2 computes."""

import argparse
import ast
from importlib.util import find_spec
import os
from pathlib import Path
import tempfile


ORIGINAL = '''        if ports != self._ports_mapping:
            if len(self._nios) > 0:
                raise NodeError("Cannot modify a cloud that is already connected.")
'''

APPEND_ONLY = '''        if ports != self._ports_mapping:
            # GOOSE Lab permits appending a TAP without changing any existing NIO.
            current = self._ports_mapping
            additions = ports[len(current):]
            interfaces = {port["interface"] for port in current}
            append_only = (
                len(additions) == 1 and ports[:len(current)] == current
                and additions[0]["type"] == "tap"
                and additions[0]["interface"].startswith("tap-")
                and additions[0]["interface"] not in interfaces
                and additions[0]["name"] == additions[0]["interface"]
                and additions[0]["port_number"] == len(current)
            )
            if self._nios and not append_only:
                raise NodeError("Cannot modify a cloud that is already connected.")
'''



NUMBERING = '''            port_number = 0
            for port in ports:
                port["port_number"] = port_number
                port_number += 1
'''

PRESERVE_NUMBERS = '''            numbers = [port.get("port_number") for port in ports]
            if (not all(isinstance(number, int) and number >= 0 for number in numbers)
                    or numbers != sorted(set(numbers))):
                for number, port in enumerate(ports):
                    port["port_number"] = number
'''

LIVE_TAP_EDIT_V1 = '''        if ports != self._ports_mapping:
            # Keep the existing NIO bindings by comparing complete port records.
            current = self._ports_mapping
            additions = ports[len(current):]
            interfaces = {port["interface"] for port in current}
            next_number = max((port["port_number"] for port in current), default=-1) + 1
            append_only = (
                len(additions) == 1 and ports[:len(current)] == current
                and additions[0]["type"] == "tap"
                and additions[0]["interface"].startswith("tap-")
                and additions[0]["interface"] not in interfaces
                and additions[0]["name"] == additions[0]["interface"]
                and additions[0].get("port_number") == next_number
            )
            removed = next((port for port in current if port not in ports), None)
            remove_only = (
                len(current) == len(ports) + 1 and len(ports) > 0 and removed
                and removed["type"] == "tap" and removed["interface"].startswith("tap-")
                and removed["port_number"] not in self._nios
                and ports == [port for port in current if port != removed]
            )
            if self._nios and not (append_only or remove_only):
                raise NodeError("Cannot modify a cloud that is already connected.")
'''

LIVE_TAP_EDIT = LIVE_TAP_EDIT_V1.replace(
    '            if self._nios and not (append_only or remove_only):',
    '''            rename_only = len(ports) == len(current) and all(
                before == after or (
                    before["type"] == "tap" and before["interface"].startswith("tap-")
                    and {**before, "name": after["name"]} == after
                ) for before, after in zip(current, ports)
            )
            if self._nios and not (append_only or remove_only or rename_only):''',
)

CONTROLLER_NUMBERING = '''        elif self._node_type in ("cloud", "nat"):
            port_number = 0
            for port in self._properties.get("ports_mapping", []):
                self._ports.append(PortFactory(port["name"], 0, 0, port_number, "ethernet", short_name=port["name"]))
                port_number += 1
'''

CONTROLLER_PRESERVE = '''        elif self._node_type in ("cloud", "nat"):
            for index, port in enumerate(self._properties.get("ports_mapping", [])):
                number = port.get("port_number", index) if self._node_type == "cloud" else index
                self._ports.append(PortFactory(port["name"], 0, 0, number, "ethernet", short_name=port["name"]))
'''


def install(target, current, original, updated, parser):
    if current == updated:
        return
    backup = target.with_suffix(".py.goose-original")
    if not backup.exists():
        backup.write_text(original, encoding="utf-8")
    elif backup.read_text(encoding="utf-8") != original:
        parser.error(f"Existing backup differs from the original {target.name} source.")
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=target.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(updated)
            output.close()
            previous = target.stat()
            os.chmod(temporary, previous.st_mode & 0o777)
            os.chown(temporary, previous.st_uid, previous.st_gid)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="verify the installed implementations")
    args = parser.parse_args()
    package = find_spec("gns3server")
    if not package or not package.origin:
        parser.error("Run using the Python environment of the GNS3 server.")
    root = Path(package.origin).parent
    cloud = root / "compute/builtin/nodes/cloud.py"
    controller = root / "controller/node.py"
    current_cloud = cloud.read_text(encoding="utf-8")
    current_controller = controller.read_text(encoding="utf-8")
    original_cloud = (current_cloud.replace(APPEND_ONLY, ORIGINAL)
                      .replace(LIVE_TAP_EDIT, ORIGINAL).replace(LIVE_TAP_EDIT_V1, ORIGINAL)
                      .replace(PRESERVE_NUMBERS, NUMBERING))
    original_controller = current_controller.replace(CONTROLLER_PRESERVE, CONTROLLER_NUMBERING)
    if (original_cloud.count(ORIGINAL) != 1 or original_cloud.count(NUMBERING) != 2
            or original_controller.count(CONTROLLER_NUMBERING) != 1):
        parser.error("Unsupported GNS3 implementation. No files changed.")
    updated_cloud = original_cloud.replace(ORIGINAL, LIVE_TAP_EDIT).replace(NUMBERING, PRESERVE_NUMBERS)
    updated_controller = original_controller.replace(CONTROLLER_NUMBERING, CONTROLLER_PRESERVE)
    files = [(cloud, current_cloud, original_cloud, updated_cloud),
             (controller, current_controller, original_controller, updated_controller)]
    for target, current, original, updated in files:
        ast.parse(updated)
        backup = target.with_suffix(".py.goose-original")
        if current != updated and backup.exists() and backup.read_text(encoding="utf-8") != original:
            parser.error(f"Existing backup differs from the original {target.name} source.")
    if all(current == updated for _, current, _, updated in files):
        print("GNS3_TAP_EDIT_ENABLED")
    elif args.check:
        print("GNS3_TAP_EDIT_COMPATIBLE")
    else:
        for target, current, original, updated in files:
            install(target, current, original, updated, parser)
        print("GNS3_TAP_EDIT_INSTALLED")


if __name__ == "__main__":
    main()
