"""Separate requested switch settings from kernel readback and historical references."""

import json
from pathlib import Path

from background_node import CASCADE, PORTS as BACKGROUND_PORTS, STAR

ROOT = Path(__file__).resolve().parents[1]
CISCO_ID = "cisco-ie-4010-4s24p-ios-15.2-4-ec"
CISCO_FIELDS = {"profile_id", "media", "speed_mbps"}
PASSPORT = json.loads((ROOT / "configs/switches/cisco-ie-4010-4s24p.json").read_bytes())
CISCO_FACTS = PASSPORT["parameters"]
CISCO = {
    "id": CISCO_ID,
    "model": PASSPORT["model"],
    "firmware": PASSPORT["firmware"],
    "ports": {media: CISCO_FACTS[f"{media}_speeds_mbps"]["value"] for media in ("copper", "sfp")},
    "min_rate_kbps": CISCO_FACTS["qos_cli_min_rate_kbps"]["value"],
    "source": PASSPORT["sources"]["qos"]["url"],
    "passport": PASSPORT,
}

EFFECTIVE_SOURCES = {"lab_assumption", "manual_override", "kernel_default", "observed_legacy",
                     "scenario_configuration", "auto", "readback"}


NPS_RATES = (100, 10)
LEGACY_PCP = [1, 1, 2, 2, 0, 0, 3, 3]
LEGACY_BUFFER = 16384
LEGACY_QUANTUM = 1514
# Historical step-2 archives precede the dedicated background adapter.
NPS_SWITCHES = {
    STAR: {"OVS": ("br-g868d722a", tuple(f"tap-868d722a{i}" for i in range(4)))},
    CASCADE: {"OVS": ("br-g0cb5c3a12e", ("tap-0cb5c3a12e0", "tap-0cb5c3a12e1", "tap-nps-near")),
              "OVS-far": ("br-s5e9197f58d", ("tap-s5e9197f500", "tap-s5e9197f501", "tap-nps-far"))},
}


def nps_project_ports(project, *, background=True):
    project = str(project)
    ports = {bridge: list(names) for bridge, names in NPS_SWITCHES.get(project, {}).values()}
    if ports and background:
        _, bridge, tap = BACKGROUND_PORTS[project]
        ports[bridge].append(tap)
    return ports


def nps_egress_profile(port, rate_mbps=100):
    """Keep 2.621 ms of HTB credit and 10.486 ms of FIFO at both line rates."""
    if type(rate_mbps) is not int or rate_mbps not in NPS_RATES:
        raise ValueError("Допустимые скорости профиля НПС — 100 и 10 Мбит/с.")
    burst = (32768 * rate_mbps + 99) // 100
    fifo = (131072 * rate_mbps + 99) // 100
    return {"backend": "tc-ets", "port": port, "limit_kbps": rate_mbps * 1000,
            "htb": {"burst_bytes": burst, "cburst_bytes": burst},
            "queue_limits": [{"unit": "bytes", "limit": fifo} for _ in range(4)],
            "strict_bands": 1, "ets_quanta_bytes": [6056, 3028, 1514],
            "pcp_to_queue": [3, 2, 1, 1, 0, 0, 0, 0], "default_queue": 3,
            "tagged_goose_queue": None, "untagged_goose_queue": None,
            "offload_profile": "measurement"}


def nps_presets():
    return [{"id": f"nps-{rate}", "name": f"НПС {rate} Мбит/с", "rate_mbps": rate,
             "config": {k: v for k, v in nps_egress_profile(None, rate).items() if k != "port"}}
            for rate in NPS_RATES]


def legacy_nps_egress_profile(tap, rate_mbps):
    """Reproduce the cascade before port normalization for historical archives."""
    return {"backend": "tc-ets", "port": tap, "limit_kbps": rate_mbps * 1000,
            "queue_limits": [{"unit": "bytes", "limit": LEGACY_BUFFER} for _ in range(4)],
            "strict_bands": 1, "ets_quanta_bytes": [LEGACY_QUANTUM] * 3, "pcp_to_queue": list(LEGACY_PCP),
            "default_queue": 1, "tagged_goose_queue": None, "untagged_goose_queue": None}


def effective(value, source):
    if source not in EFFECTIVE_SOURCES or value is None:
        raise ValueError("Фактическому параметру нужны применённое значение и источник.")
    return {"value": value, "source": source}


def switch_snapshot(bridge, qos, experiment):
    """Record intent and observed state independently."""
    models = set()
    ports = {}
    for name, config in qos["port_configs"].items():
        current = qos.get("port_status", {}).get(name, {})
        if profile := config.get("profile_id"):
            models.add(profile)
        ports[name] = {"passport_id": config.get("profile_id"),
                       "configured": {key: value for key, value in config.items() if key != "port"},
                       "effective": current.get("effective", {}),
                       "verified": current.get("verified", False)}
    return {"format": "goose-switch-snapshot/v1",
            "passports": {CISCO_ID: PASSPORT} if CISCO_ID in models else {},
            "virtual_switch": {"bridge": bridge, "ports": ports, "issues": qos.get("issues", [])},
            "experiment": experiment}


def validate_profile(config):
    if config["profile_id"] != CISCO_ID:
        raise ValueError("Неизвестный профиль коммутатора.")
    media, speed = config["media"], config["speed_mbps"]
    if not isinstance(media, str) or type(speed) is not int or speed not in CISCO["ports"].get(media, ()):
        raise ValueError("Проверьте тип и паспортную скорость порта Cisco.")
    limit, goose = config["limit_kbps"], config["goose_min_kbps"]
    minimum = CISCO["min_rate_kbps"]
    if not minimum <= limit <= speed * 1000:
        raise ValueError(f"Выходной лимит Cisco должен быть от {minimum} до {speed * 1000} кбит/с.")
    if goose and not minimum <= goose <= limit - minimum:
        raise ValueError(f"Для двух классов Cisco требуется минимум {minimum} кбит/с на каждый класс.")
