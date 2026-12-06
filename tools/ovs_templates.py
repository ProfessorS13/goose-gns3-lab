"""Store portable, ordinal OVS templates without project or TAP identifiers."""

import json
from uuid import UUID

from lab_ovs import mirror_directions


def read_template(directory, identifier, *, presets=None):
    try:
        key = str(UUID(identifier))
        filename = f"{key}.json"
        if presets is not None and (presets / filename).is_file():
            directory = presets
        result = json.loads((directory / filename).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, TypeError, AttributeError):
        raise LookupError("Шаблон коммутатора не найден.") from None
    if not isinstance(result, dict) or result.get("version") != 1:
        raise ValueError("Версия шаблона коммутатора не поддерживается.")
    if not isinstance(result.get("name"), str) or not isinstance(result.get("ports"), list):
        raise ValueError("Шаблон коммутатора должен содержать имя и список портов.")
    return result


def template_ports(config, policies, mappings, *, sources=None):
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
        if sources and tap in sources:
            translated[-1]["qos_sources"] = sources[tap]
    return translated, remap_mirror(config["mirror"], {name: index for index, name in enumerate(names)})


def remap_mirror(mirror, ports):
    if mirror is None:
        return None
    mirror = mirror_directions(mirror)
    return {"output": ports[mirror["output"]],
            "ingress": sorted(ports[port] for port in mirror["ingress"]),
            "egress": sorted(ports[port] for port in mirror["egress"])}
