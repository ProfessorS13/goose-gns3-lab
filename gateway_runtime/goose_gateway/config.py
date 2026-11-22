"""
Конфигурация шлюза GOOSE → OPC UA и её загрузка из JSON.

Подписка (Subscription) описывает один поток GOOSE: по каким признакам его
узнать (APPID, MAC источника, GoCBRef) и как назвать узлы OPC UA.
Состав DataSet берётся одним из трёх способов:
  1. из файла конфигурации конфигуратора (часть 1): "publisher_config";
  2. прямо в подписке: "dataset": [{"name", "type", "description"}];
  3. динамически: ни того ни другого нет — узлы Data_00, Data_01 … создаются
     по первому принятому кадру, тип берётся из тега MMS Data.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from typing import List, Optional

from goose_common.config import load_config as load_publisher_config
from goose_common.data_types import SignalType
from goose_common.goose_codec import bytes_to_mac, mac_to_bytes

GATEWAY_FORMAT = "goose-gateway"
DEFAULT_ENDPOINT = "opc.tcp://0.0.0.0:4840/goose-gateway/"

# Политики безопасности OPC UA, которые можно указать в JSON
SECURITY_POLICY_NAMES = [
    "None",
    "Basic256Sha256_Sign",
    "Basic256Sha256_SignAndEncrypt",
    "Aes128Sha256RsaOaep_Sign",
    "Aes128Sha256RsaOaep_SignAndEncrypt",
    "Aes256Sha256RsaPss_Sign",
    "Aes256Sha256RsaPss_SignAndEncrypt",
]


class GatewayConfigError(ValueError):
    """Ошибка в файле конфигурации шлюза; текст пригоден для показа пользователю."""


@dataclass
class DataSetEntry:
    """Описание одного элемента DataSet для статического маппинга."""
    name: str
    type: SignalType
    description: str = ""


@dataclass
class Subscription:
    name: str                                  # имя объекта OPC UA, часть NodeId
    appid: Optional[int] = None                # None — не проверять
    src_mac: Optional[str] = None
    dst_mac: Optional[str] = None
    gocb_ref: Optional[str] = None
    conf_rev: Optional[int] = None             # ожидаемый confRev (для статического DataSet)
    dataset: Optional[List[DataSetEntry]] = None   # None — динамический маппинг
    collapse_structures: bool = False              # True — один узел на сигнал {value,q,t}
    description: str = ""

    def matches(self, appid: int, src_mac: str, dst_mac: str, gocb_ref: str) -> bool:
        """Подходит ли кадр под фильтр. Незаданные признаки не проверяются."""
        if self.appid is not None and appid != self.appid:
            return False
        if self.src_mac is not None and src_mac.upper() != self.src_mac:
            return False
        if self.dst_mac is not None and dst_mac.upper() != self.dst_mac:
            return False
        if self.gocb_ref is not None and gocb_ref != self.gocb_ref:
            return False
        return True

    @property
    def is_dynamic(self) -> bool:
        return self.dataset is None


@dataclass
class UserAccount:
    name: str
    password_sha256: str


@dataclass
class OpcUaSettings:
    endpoint: str = DEFAULT_ENDPOINT
    server_name: str = "GOOSE-OPC UA Gateway"
    application_uri: str = "urn:goose-suite:gateway"
    namespace_uri: str = "urn:goose-suite:goose"
    root_folder: str = "GOOSE"
    security_policies: List[str] = field(default_factory=lambda: ["None"])
    certificate: str = "pki/server_cert.der"
    private_key: str = "pki/server_key.pem"
    allow_anonymous: bool = True
    users: List[UserAccount] = field(default_factory=list)
    nodeset_files: List[str] = field(default_factory=list)  # NodeSet2 для загрузки при старте


@dataclass
class GatewayConfig:
    iface: str = ""
    use_bpf: bool = True                       # фильтр ядра "ether proto 0x88b8"
    auto_discover: bool = False                # создавать узлы для неизвестных GoCB
    ttl_margin_ms: int = 0                     # запас к timeAllowedtoLive перед «потерей связи»
    opcua: OpcUaSettings = field(default_factory=OpcUaSettings)
    subscriptions: List[Subscription] = field(default_factory=list)
    base_dir: str = "."                        # каталог файла конфигурации (для относительных путей)

    def resolve(self, path: str) -> str:
        return path if os.path.isabs(path) else os.path.join(self.base_dir, path)


# ---------------------------------------------------------------- вспомогательное

_NAME_RE = re.compile(r"[^A-Za-z0-9_.\-]")


def safe_node_name(text: str) -> str:
    """
    Имя для NodeId и BrowseName. Оставляем латиницу, цифры, точку, дефис и '_':
    у части SCADA-клиентов (и у «Матрикона» в путях тегов) символы '$', '/', пробел
    вызывают проблемы при привязке. Пример: IED1LD0/LLN0$GO$gcb01 -> IED1LD0_LLN0_GO_gcb01.
    """
    cleaned = _NAME_RE.sub("_", text.strip()).strip("_")
    return cleaned or "GOOSE"


def hash_password(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


def _parse_int(raw, title: str) -> Optional[int]:
    if raw is None or raw == "":
        return None
    try:
        return int(raw, 0) if isinstance(raw, str) else int(raw)
    except (TypeError, ValueError):
        raise GatewayConfigError(f"{title}: не число «{raw}»") from None


def _parse_mac(raw, title: str) -> Optional[str]:
    if not raw:
        return None
    try:
        return bytes_to_mac(mac_to_bytes(str(raw)))
    except ValueError as exc:
        raise GatewayConfigError(f"{title}: {exc}") from None


def _parse_dataset(items, title: str) -> List[DataSetEntry]:
    result = []
    for index, item in enumerate(items, start=1):
        try:
            stype = SignalType(str(item["type"]).upper())
        except (KeyError, ValueError):
            raise GatewayConfigError(f"{title}, элемент {index}: неизвестный тип "
                                     f"«{item.get('type')}»") from None
        if stype in (SignalType.STRUCTURE, SignalType.ARRAY):
            raise GatewayConfigError(f"{title}, элемент {index}: {stype.value} не указывают — "
                                     f"перечислите его поля по порядку как отдельные элементы")
        name = str(item.get("name") or f"Data_{index - 1:02d}")
        result.append(DataSetEntry(name, stype, str(item.get("description", ""))))
    return result


def subscription_from_publisher(path: str, name: Optional[str] = None) -> Subscription:
    """Подписка по файлу конфигуратора (часть 1): фильтр и имена сигналов берутся оттуда."""
    try:
        cfg, signals = load_publisher_config(path)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise GatewayConfigError(f"не удалось прочитать конфигурацию публикатора {path}: {exc}") from None
    return Subscription(
        name=safe_node_name(name or cfg.go_id or cfg.gocb_ref),
        appid=cfg.appid,
        src_mac=bytes_to_mac(mac_to_bytes(cfg.src_mac)),
        gocb_ref=cfg.gocb_ref,
        conf_rev=cfg.conf_rev,
        dataset=[DataSetEntry(sig.name, sig.type, sig.description) for sig in signals],
        collapse_structures=True,
        description=f"{cfg.gocb_ref} (DatSet {cfg.dat_set})",
    )


def _parse_subscription(raw: dict, index: int, base_dir: str) -> Subscription:
    title = f"subscriptions[{index}]"
    if raw.get("publisher_config"):
        path = raw["publisher_config"]
        sub = subscription_from_publisher(path if os.path.isabs(path) else os.path.join(base_dir, path),
                                          raw.get("name"))
    else:
        sub = Subscription(name=safe_node_name(str(raw.get("name") or f"GOOSE{index + 1}")))
    # Явные поля подписки перекрывают взятые из конфигурации публикатора
    if "name" in raw:
        sub.name = safe_node_name(str(raw["name"]))
    if "appid" in raw:
        sub.appid = _parse_int(raw["appid"], f"{title}.appid")
    if "src_mac" in raw:
        sub.src_mac = _parse_mac(raw["src_mac"], f"{title}.src_mac")
    if "dst_mac" in raw:
        sub.dst_mac = _parse_mac(raw["dst_mac"], f"{title}.dst_mac")
    if "gocb_ref" in raw:
        sub.gocb_ref = raw["gocb_ref"] or None
    if "conf_rev" in raw:
        sub.conf_rev = _parse_int(raw["conf_rev"], f"{title}.conf_rev")
    if "dataset" in raw:
        sub.dataset = None if raw["dataset"] is None else _parse_dataset(raw["dataset"], title)
        # Явный dataset перечисляет листья вручную — структуры разворачиваем по-старому
        sub.collapse_structures = False
    if "collapse_structures" in raw:
        sub.collapse_structures = bool(raw["collapse_structures"])
    if "description" in raw:
        sub.description = str(raw["description"])
    if sub.appid is None and sub.src_mac is None and sub.gocb_ref is None:
        raise GatewayConfigError(f"{title} ({sub.name}): задайте хотя бы один признак "
                                 f"фильтра — appid, src_mac или gocb_ref")
    return sub


def config_from_dict(raw: dict, base_dir: str = ".", check: bool = True) -> GatewayConfig:
    if raw.get("format") not in (None, GATEWAY_FORMAT):
        raise GatewayConfigError(f"это не конфигурация шлюза (format={raw.get('format')}); "
                                 f"файл конфигуратора подключают через --publisher-config")
    capture = raw.get("capture", {})
    opc = raw.get("opcua", {})
    settings = OpcUaSettings()
    for key in ("endpoint", "server_name", "application_uri", "namespace_uri", "root_folder",
                "certificate", "private_key"):
        if key in opc:
            setattr(settings, key, str(opc[key]))
    if "allow_anonymous" in opc:
        settings.allow_anonymous = bool(opc["allow_anonymous"])
    if "security_policies" in opc:
        policies = list(opc["security_policies"])
        unknown = [p for p in policies if p not in SECURITY_POLICY_NAMES]
        if unknown or not policies:
            raise GatewayConfigError(f"opcua.security_policies: неизвестные политики {unknown}; "
                                     f"допустимы {SECURITY_POLICY_NAMES}")
        settings.security_policies = policies
    if "nodeset_files" in opc:
        paths = opc["nodeset_files"]
        if not isinstance(paths, list):
            raise GatewayConfigError("opcua.nodeset_files: ожидается список путей к файлам NodeSet2")
        settings.nodeset_files = [str(p) for p in paths]
    for user in opc.get("users", []):
        if not user.get("name") or not user.get("password_sha256"):
            raise GatewayConfigError("opcua.users: у каждого пользователя нужны name и password_sha256 "
                                     "(хеш выдаёт: python run_gateway.py --hash-password)")
        settings.users.append(UserAccount(str(user["name"]), str(user["password_sha256"]).lower()))
    if not settings.allow_anonymous and not settings.users:
        raise GatewayConfigError("анонимный вход запрещён, но пользователи не заданы")

    cfg = GatewayConfig(
        iface=str(capture.get("iface", "")),
        use_bpf=bool(capture.get("use_bpf", True)),
        auto_discover=bool(raw.get("auto_discover", False)),
        ttl_margin_ms=int(raw.get("supervision", {}).get("ttl_margin_ms", 0)),
        opcua=settings,
        base_dir=base_dir,
    )
    cfg.subscriptions = [_parse_subscription(item, i, base_dir)
                         for i, item in enumerate(raw.get("subscriptions", []))]
    if check:
        validate(cfg)
    return cfg


def validate(cfg: GatewayConfig) -> None:
    for path in cfg.opcua.nodeset_files:
        resolved = cfg.resolve(path)
        if not os.path.isfile(resolved):
            raise GatewayConfigError(f"opcua.nodeset_files: файл не найден: {resolved}")
    names = [s.name for s in cfg.subscriptions]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise GatewayConfigError(f"имена подписок должны быть уникальны: {duplicates}")
    for sub in cfg.subscriptions:
        if sub.dataset:
            entry_names = [e.name for e in sub.dataset]
            dup = sorted({n for n in entry_names if entry_names.count(n) > 1})
            if dup:
                raise GatewayConfigError(f"{sub.name}: повторяются имена сигналов {dup}")
    if not cfg.subscriptions and not cfg.auto_discover:
        raise GatewayConfigError("нет ни одной подписки и выключено auto_discover — "
                                 "шлюзу нечего публиковать")


def load_gateway_config(path: str) -> GatewayConfig:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        raise GatewayConfigError(f"не удалось прочитать {path}: {exc}") from None
    return config_from_dict(raw, os.path.dirname(os.path.abspath(path)))
