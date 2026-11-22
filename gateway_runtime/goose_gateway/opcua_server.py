"""
OPC UA сервер шлюза на asyncua.

Адресное пространство (ns — индекс пространства имён namespace_uri):

    Objects
    └── GOOSE                               ns=<ns>;s=GOOSE
        └── IED1_GOOSE1                     ns=<ns>;s=GOOSE.IED1_GOOSE1        (поток GOOSE)
            ├── Status                      ns=<ns>;s=GOOSE.IED1_GOOSE1.Status
            │   ├── Online   Boolean        ns=<ns>;s=GOOSE.IED1_GOOSE1.Status.Online
            │   ├── StNum, SqNum, ConfRev, TimeAllowedToLive, EventTime …
            └── DataSet                     ns=<ns>;s=GOOSE.IED1_GOOSE1.DataSet
                ├── Q0.Pos.stVal  Int32     ns=<ns>;s=GOOSE.IED1_GOOSE1.DataSet.Q0.Pos.stVal
                ├── PTOC1.Op.general Boolean
                └── MMXU1.TotW.mag Float …

NodeId строковые и не зависят от порядка запуска: тег, привязанный в «Матриконе»,
остаётся рабочим после перезапуска шлюза и после добавления новых потоков.

Если задан `opcua.nodeset_files`, перед созданием GOOSE-дерева загружаются внешние
NodeSet2 (DI → библиотека типов → модели экземпляров). Их узлы живут в своих
пространствах имён рядом с `urn:goose-suite:goose` и не привязаны к GOOSE автоматически.

Метки времени и статусы:
  * SourceTimestamp = метка t из GOOSE (момент изменения данных у публикатора),
    ServerTimestamp = момент приёма кадра шлюзом;
  * до первого кадра — BadWaitingForInitialData;
  * кадров нет дольше timeAllowedtoLive — статус BadCommunicationError, Status.Online = False.
    По OPC UA Part 4 при статусе Bad клиент получает значение null; последнее значение
    шлюз хранит и вернёт с первым же кадром после восстановления связи;
  * не совпал тип или confRev — BadTypeMismatch / BadConfigurationError;
  * Quality (X.q) с validity invalid/questionable делает статус соседних значений Bad/Uncertain.
"""
from __future__ import annotations

import dataclasses
import hashlib
import hmac
import logging
import socket
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from asyncua import Server, ua
from asyncua.common import xmlimporter
from asyncua.common.xmlimporter import XmlImporter
from asyncua.server.user_managers import User, UserManager, UserRole

from .config import GatewayConfig
from .core import STATUS_VARIABLES, StreamState, StreamUpdate
from .mapping import (BAD_COMMUNICATION_ERROR, BAD_WAITING_FOR_INITIAL_DATA, GOOD,
                      INITIAL_VALUE)

log = logging.getLogger(__name__)


async def _skip_required_models_check(self, xmlpath=None, xmlstring=None):
    """Как в validate_nodeset.py: DI грузим вручную, PublicationDate не нужен."""
    return None


VARIANT_TYPES = {
    "Boolean": ua.VariantType.Boolean,
    "Int32": ua.VariantType.Int32,
    "UInt16": ua.VariantType.UInt16,
    "UInt32": ua.VariantType.UInt32,
    "Float": ua.VariantType.Float,
    "Double": ua.VariantType.Double,
    "DateTime": ua.VariantType.DateTime,
    "String": ua.VariantType.String,
}

# В asyncua 1.x поле статуса DataValue называется StatusCode_, в 2.x — StatusCode
_DV_FIELDS = {f.name for f in dataclasses.fields(ua.DataValue)}
_DV_STATUS_FIELD = "StatusCode" if "StatusCode" in _DV_FIELDS else "StatusCode_"


def make_data_value(value: Any, opc_type: str, status: int,
                    source_time: Optional[datetime], server_time: datetime) -> ua.DataValue:
    kwargs = {
        "Value": ua.Variant(value, VARIANT_TYPES[opc_type]),
        _DV_STATUS_FIELD: ua.StatusCode(status),
        "SourceTimestamp": source_time,
        "ServerTimestamp": server_time,
    }
    return ua.DataValue(**kwargs)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class PasswordUserManager(UserManager):
    """Проверка логина и пароля по SHA-256 из конфигурации; анонимный вход — по настройке."""

    def __init__(self, users: Dict[str, str], allow_anonymous: bool):
        self._users = users
        self._allow_anonymous = allow_anonymous

    def get_user(self, iserver, username=None, password=None, certificate=None):
        # asyncua передаёт сюда сертификат защищённого канала и при анонимном входе,
        # поэтому анонимный вход определяем только по отсутствию имени пользователя
        if username is None:
            return User(role=UserRole.User, name="anonymous") if self._allow_anonymous else None
        expected = self._users.get(username)
        if expected is None or password is None:
            return None
        if isinstance(password, bytes):
            password = password.decode("utf-8", "replace")
        given = hashlib.sha256(password.encode("utf-8")).hexdigest()
        return User(role=UserRole.User, name=username) if hmac.compare_digest(given, expected) else None


class GatewayServer:
    def __init__(self, cfg: GatewayConfig):
        self.cfg = cfg
        self.server: Optional[Server] = None
        self.ns = 0
        self._root = None
        # NodeId -> (тип OPC UA, последнее значение); нужно, чтобы при потере связи
        # оставить последнее значение и сменить только статус
        self._data_nodes: Dict[str, Dict[str, list]] = {}
        self._created: Dict[str, bool] = {}

    # ------------------------------------------------------------ запуск

    async def _setup_security(self, server: Server) -> None:
        opc = self.cfg.opcua
        policies = [ua.SecurityPolicyType.NoSecurity if name == "None"
                    else getattr(ua.SecurityPolicyType, name) for name in opc.security_policies]
        server.set_security_policy(policies)
        if all(name == "None" for name in opc.security_policies):
            return
        from cryptography.x509.oid import ExtendedKeyUsageOID
        from asyncua.crypto.cert_gen import setup_self_signed_certificate

        cert_path = Path(self.cfg.resolve(opc.certificate))
        key_path = Path(self.cfg.resolve(opc.private_key))
        cert_path.parent.mkdir(parents=True, exist_ok=True)
        key_path.parent.mkdir(parents=True, exist_ok=True)
        host = socket.gethostname()
        # Самоподписанный сертификат создаётся при первом запуске, если его нет.
        # ApplicationUri в сертификате обязан совпадать с application_uri сервера
        await setup_self_signed_certificate(
            key_path, cert_path, opc.application_uri, host,
            [ExtendedKeyUsageOID.SERVER_AUTH, ExtendedKeyUsageOID.CLIENT_AUTH],
            {"countryName": "RU", "organizationName": "goose-suite", "commonName": opc.server_name})
        await server.load_certificate(str(cert_path))
        await server.load_private_key(str(key_path))
        log.info("Сертификат сервера: %s (его нужно добавить в доверенные на стороне SCADA)",
                 cert_path)

    async def _load_nodesets(self, server: Server) -> None:
        """Загрузить внешние NodeSet2 до создания GOOSE-дерева."""
        files = self.cfg.opcua.nodeset_files
        if not files:
            return

        # Проверку RequiredModel отключаем только на время импорта: у файлов
        # UA-ModelCompiler нет PublicationDate, а DI подключаем первым вручную.
        sentinel = object()
        original_check = getattr(xmlimporter.XmlImporter, "_check_required_models", sentinel)
        xmlimporter.XmlImporter._check_required_models = _skip_required_models_check
        try:
            for raw_path in files:
                path = Path(self.cfg.resolve(raw_path))
                # DI содержит редакторские узлы DesignToolOnly — грузим нестрого.
                is_di = "di.nodeset2.xml" in path.name.lower()
                try:
                    importer = XmlImporter(server, strict_mode=not is_di)
                except TypeError:  # совместимость со старыми версиями asyncua
                    importer = XmlImporter(server)
                await importer.import_xml(str(path))
                log.info("NodeSet2 загружен: %s (strict=%s)", path, not is_di)
        finally:
            if original_check is sentinel:
                delattr(xmlimporter.XmlImporter, "_check_required_models")
            else:
                xmlimporter.XmlImporter._check_required_models = original_check

    async def start(self) -> None:
        opc = self.cfg.opcua
        users = {u.name: u.password_sha256 for u in opc.users}
        server = Server(user_manager=PasswordUserManager(users, opc.allow_anonymous))
        await server.init()
        server.set_endpoint(opc.endpoint)
        server.set_server_name(opc.server_name)
        await server.set_application_uri(opc.application_uri)
        await server.set_build_info("urn:goose-suite", "goose-suite", "GOOSE-OPC UA Gateway",
                                    "1.0", "1", _now())
        tokens = []
        if opc.allow_anonymous:
            tokens.append(ua.AnonymousIdentityToken)
        if users:
            tokens.append(ua.UserNameIdentityToken)
        if hasattr(server, "set_identity_tokens"):
            server.set_identity_tokens(tokens)
        await self._setup_security(server)
        await self._load_nodesets(server)

        self.ns = await server.register_namespace(opc.namespace_uri)
        self._root = await server.nodes.objects.add_folder(
            ua.NodeId(opc.root_folder, self.ns), ua.QualifiedName(opc.root_folder, self.ns))
        self.server = server
        await server.start()

        host = urlparse(opc.endpoint).hostname
        log.info("OPC UA сервер запущен: %s, пространство имён %s (ns=%d)",
                 opc.endpoint, opc.namespace_uri, self.ns)
        if host in ("0.0.0.0", "::"):
            log.warning("Endpoint на %s: сервер слушает все интерфейсы, но клиенту в GetEndpoints "
                        "вернётся адрес %s. Если SCADA не подключается, укажите в opcua.endpoint "
                        "IP-адрес шлюза, видимый со SCADA", host, host)

    async def stop(self) -> None:
        if self.server is not None:
            await self.server.stop()
            self.server = None

    # ------------------------------------------------------------ узлы

    def _nid(self, *parts: str) -> ua.NodeId:
        return ua.NodeId(".".join((self.cfg.opcua.root_folder,) + parts), self.ns)

    async def _add_variable(self, parent, nodeid: ua.NodeId, name: str, opc_type: str,
                            description: str = ""):
        node = await parent.add_variable(nodeid, ua.QualifiedName(name, self.ns),
                                         INITIAL_VALUE[opc_type], varianttype=VARIANT_TYPES[opc_type])
        if description:
            await node.write_attribute(ua.AttributeIds.Description,
                                       ua.DataValue(ua.Variant(ua.LocalizedText(description))))
        await self.server.write_attribute_value(
            nodeid, make_data_value(INITIAL_VALUE[opc_type], opc_type,
                                    BAD_WAITING_FOR_INITIAL_DATA, None, _now()))
        return node

    async def add_stream(self, stream: StreamState) -> None:
        """Объект потока со вложенными Status и DataSet."""
        name = stream.sub.name
        obj = await self._root.add_object(self._nid(name), ua.QualifiedName(name, self.ns))
        if stream.sub.description:
            await obj.write_attribute(ua.AttributeIds.Description,
                                      ua.DataValue(ua.Variant(ua.LocalizedText(stream.sub.description))))
        status = await obj.add_object(self._nid(name, "Status"), ua.QualifiedName("Status", self.ns))
        for var_name, opc_type, description in STATUS_VARIABLES:
            await self._add_variable(status, self._nid(name, "Status", var_name), var_name,
                                     opc_type, description)
        await obj.add_object(self._nid(name, "DataSet"), ua.QualifiedName("DataSet", self.ns))
        self._data_nodes[name] = {}
        if stream.variables is not None:
            await self._add_dataset_nodes(stream)

    async def _add_dataset_nodes(self, stream: StreamState) -> None:
        name = stream.sub.name
        dataset = self.server.get_node(self._nid(name, "DataSet"))
        for var in stream.variables:
            nodeid = self._nid(name, "DataSet", var.name)
            await self._add_variable(dataset, nodeid, var.name, var.opc_type, var.description)
            self._data_nodes[name][nodeid.Identifier] = [var.opc_type, INITIAL_VALUE[var.opc_type]]
        log.info("%s: в DataSet %d переменных", name, len(stream.variables))

    # ------------------------------------------------------------ обновление значений

    async def apply(self, stream: StreamState, update: StreamUpdate, received: datetime) -> None:
        name = stream.sub.name
        if update.new_layout:
            await self._add_dataset_nodes(stream)

        for var_name, opc_type, _description in STATUS_VARIABLES:
            await self.server.write_attribute_value(
                self._nid(name, "Status", var_name),
                make_data_value(update.status[var_name], opc_type, GOOD, received, received))

        if update.data is None:
            return
        nodes = self._data_nodes[name]
        for index, (var, (value, status)) in enumerate(zip(stream.variables, update.data)):
            source_time = (update.source_times[index]
                           if update.source_times and index < len(update.source_times) else None)
            if source_time is None:
                source_time = update.source_time
            nodeid = self._nid(name, "DataSet", var.name)
            cached = nodes[nodeid.Identifier]
            if value is None:
                value = cached[1]          # при ошибке оставляем прежнее значение нужного типа
            else:
                cached[1] = value
            await self.server.write_attribute_value(
                nodeid, make_data_value(value, var.opc_type, status, source_time, received))

    async def mark_offline(self, stream: StreamState) -> None:
        """Связь потеряна: Online = False, значения DataSet — последние, со статусом BadCommunicationError."""
        name = stream.sub.name
        now = _now()
        await self.server.write_attribute_value(
            self._nid(name, "Status", "Online"), make_data_value(False, "Boolean", GOOD, now, now))
        for identifier, (opc_type, value) in self._data_nodes.get(name, {}).items():
            await self.server.write_attribute_value(
                ua.NodeId(identifier, self.ns),
                make_data_value(value, opc_type, BAD_COMMUNICATION_ERROR, None, now))
