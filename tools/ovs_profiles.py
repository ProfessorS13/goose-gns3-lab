"""Documented model data and provenance for effective virtual switch settings."""

import json
from pathlib import Path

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
                     "scenario_configuration"}


def effective(value, source):
    if source not in EFFECTIVE_SOURCES or value is None:
        raise ValueError("Фактическому параметру нужны применённое значение и источник.")
    return {"value": value, "source": source}


def switch_snapshot(bridge, qos, experiment):
    """A passport supplies constraints. Only live readback populates port settings."""
    models = set()
    ports = {}
    for name, config in qos["port_configs"].items():
        current = qos.get("port_status", {}).get(name, {})
        data = current.get("effective")
        if data is None:
            data = {key: effective(value, "observed_legacy") for key, value in config.items()
                    if key not in {"port", "profile_id"}}
            data["scheduler"] = effective("ovsdb_linux_htb", "observed_legacy")
        if profile := config.get("profile_id"):
            models.add(profile)
        ports[name] = {"passport_id": config.get("profile_id"), "effective": data,
                       "verified": current.get("verified", True)}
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
