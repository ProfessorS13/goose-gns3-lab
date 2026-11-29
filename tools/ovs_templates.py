"""Store portable, ordinal OVS templates without project or TAP identifiers."""

import json
from uuid import UUID

from lab_ovs import mirror_directions


def read_template(directory, identifier):
    try:
        key = str(UUID(identifier))
        result = json.loads((directory / f"{key}.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, TypeError, AttributeError):
        raise LookupError("Шаблон коммутатора не найден.") from None
    if result.get("version") != 1:
        raise ValueError("Версия шаблона коммутатора не поддерживается.")
    return result


def template_ports(config, policies, mappings):
    ordered = sorted((item for item in mappings if item["type"] == "tap"), key=lambda item: item["port_number"])
    names = [item["interface"] for item in ordered]
    if not names or len(names) != len(set(names)) or set(names) != config["ports"].keys():
        raise ValueError("Состав портов схемы и моста OVS должен совпадать для сохранения шаблона.")
    translated = []
    for entry in ordered:
        tap = entry["interface"]
        policy = policies.get(tap)
        translated.append({"label": entry["name"], "settings": config["ports"][tap],
                           "qos": {key: value for key, value in policy.items() if key != "port"} if policy else None})
    return translated, remap_mirror(config["mirror"], {name: index for index, name in enumerate(names)})


def remap_mirror(mirror, ports):
    if mirror is None:
        return None
    mirror = mirror_directions(mirror)
    return {"output": ports[mirror["output"]],
            "ingress": sorted(ports[port] for port in mirror["ingress"]),
            "egress": sorted(ports[port] for port in mirror["egress"])}
