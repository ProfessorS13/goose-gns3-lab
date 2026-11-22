# AGENTS.md — карта проекта GOOSE Lab для GNS3

Этот файл — isotropный источник сведений о структуре и логике проекта. **Читай его первым** вместо повторного прочтения всего кода. Wenn нужно изменить код, читай только конкретный файл(ы) из раздела «Куда править».

- Версия комплекта: `0.3.2-live.2` (`VERSION`).
- Языки: C11 (устройство), Python 3 (инструменты/службы/шлюз), JavaScript (панель GNS3 Web), JSON Schema 2020-12, systemd, Dockerfile, sh.
- Все пути ниже — от корня репозитория.

## 0. Правила работы с репозиторием

1. Начни с этого файла; при необходимости уточняй только конкретный модуль по его имени.
2. Перед изменениями: `git status --short`; после: `make test`, `make verify`, при изменении C — `make build && make check-image`, при изменении любого отслеживаемого файла — `python3 tools/verify_release.py`.
3. **Важно (текущее состояние рабочего дерева):** `RELEASE_MANIFEST.json`, `assets/panel/panel.{js,css}`, `scripts/deploy_lab.py`, `tools/gns3_autostart.py`, `tools/lab_panel.py`, `изменения.txt` — изменены, но не закоммичены; `gateway_runtime/` и `tools/goose_gateway_manager.py` — untracked. Манифест уже не совпадает с файлами (например, размер `изменения.txt` в манифесте 10858, на диске 15673). Любая правка файлов из манифеста требует его пересчёта, иначе `verify_release.py` и `deploy_lab.py` упадёт.
4. Коммитить только по явной просьбе пользователя.

## 1. Что это за проект

Лабораторный стенд IEC 61850 GOOSE поверх GNS3 2.2. Docker-узлы (`uso-01`, `uso-02`, `kc-01`, плюс `goose-04` для шлюза) моделируют устройства; Open vSwitch + TAP-порты образуют изолированный L2-мост. Службы на GNS3 VM автозапускают C-приложение в контейнерах и поднимают HTTP-панель, встраиваемую в GNS3 Web UI. Оператор видит публикации/приём, меняет DataSet, настраивает OVS и порты, строит графики, запускает захват и Wireshark, загружает NodeSet2 в OPC UA-шлюз.

### Высокоуровневая схема

```
 configs/project*.json ──generate_configs.py──> generated/{base,multipub}/*.json
        │                                             │
        │ schemas/*.json + config_core.py             │ (копируется в контейнер)
        ▼                                             ▼
 deploy_lab.py (создаёт GNS3-проект, мост/TAP, узлы, systemd, Web UI)
        │
        ├─> gns3_autostart.py ──> docker exec: goose-device --config <device>.json
        │                              │  (src/device/*.c + libIEC61850)
        │                              ├─ GOOSE-кадры → OVS/TAP → eth0
        │                              ├─ UNIX DGRAM /run/goose-device-control/<run>.sock (get/set DataSet)
        │                              └─ файловый лог /opt/goose-device/artifacts/logs/<exp>/<dev>/<run>.log
        │
        ├─> lab_panel.py :8089 ──> GNS3 API v2, OVS (ovs-vsctl), Docker (ip/dumpcap/tshark),
        │       ▲                 state-директория /var/lib/gns3-lab-panel/<project>/
        │       │                 и goose_gateway_manager.py → gateway_runtime (GOOSE→OPC UA)
        │       │
        └─> assets/panel/panel.js (в GNS3 Web UI, endpoint из data-panel-api)
                polling /panel/<project>/map (1.5 c), /metrics (2 c), карточки node/link
```

## 2. Карта каталогов

| Путь | Ответственность |
|---|---|
| `src/device/` | C11-приложение устройства: конфиг, публикации, подписки, управление, логи. |
| `gateway_runtime/` | Python-шлюз `goose-04`: GOOSE → OPC UA (asyncua + scapy), свой BER/GOOSE/PCAP-кодек. **Не в git** (untracked), но нужен панели. |
| `tools/` | Генерация/проверка конфигов, HTTP-панель, автозапуск, OVS, захват, мониторинг, сбор логов, менеджер шлюза. |
| `tools/kits/` | Архивные установщики патчей (`console-color-kit*`, `file-logging-kit`) + прототип `log-import-core`. В рантайм не импортируются, но перечислены в манифесте. |
| `scripts/` | `deploy_lab.py`, systemd-юниты, install/runtime-скрипты, `check-image.sh`. |
| `configs/` | Проектные JSON (base/multipub), `gns3-autostart.json`. |
| `generated/` | Сгенерированные автономные конфиги устройств + `manifest.json` с SHA-256. |
| `schemas/` | JSON Schema 2020-12 для project- и device-документов. |
| `assets/panel/` | `panel.js` (1803 строки) + `panel.css` — UI панели; `assets/symbols/goose-plc.svg` — иконка узла. |
| `tests/` | 83 теста (unittest + C-драйверы). |
| `docs/` | 01–09: замена проекта, архитектура, приёмка, логи, панель, обзор, развёртывание; `PROVENANCE.json`, `VERIFICATION.json`, `history/`. |
| `RELEASE_MANIFEST.json` | 137 записей path/bytes/sha256 + `local_patch` (0.3.2-color.2). Используется `verify_release.py` и `deploy_lab.py`. |
| `изменения.txt` | Операционный журнал правок развёрнутого стенда (13 записей, absolutные пути, проверки). Актуален для live.2, часть записей ещё не закоммичена. |

## 3. Команды (быстрый справочник)

```bash
make test          # python3 -m unittest discover -s tests -v
make verify        # verify_generated.py для base и multipub
make build         # docker build -t goose-device:$(cat VERSION) .
make check-image   # sh scripts/check-image.sh goose-device:0.3.2-live.2 (6 x --check-config)
python3 tools/verify_release.py
python3 tools/check_config.py configs/project.json
python3 tools/generate_configs.py configs/project.json --output generated/custom
sudo python3 scripts/deploy_lab.py --create goose-demo --check
sudo python3 scripts/deploy_lab.py --create goose-demo
```

Pytest не используется. C-тесты компилируются внутри unittest (нужен `cc`/`gcc`). Локально без компилятора часть тестов пропускается.

Фактическое состояние проверок на текущем окружении (Python 3.9): `make test` → 80 OK + 1 ERROR — `test_live_monitor` не импортируется из-за `tuple | None` в `tools/live_monitor.py:34` (нужен Python ≥3.10, как-written в README); `make verify` → `GENERATED_OK` для обоих профилей; `verify_release.py` → `RELEASE_INTEGRITY_ERROR` из-за устаревшего манифеста (см. §0). Это не регрессии от правки документации.

## 4. Подсистема C-устройства (`src/device/`)

Бинарник `goose-device` собирается в Docker (`docker/Makefile.device` → `examples/goose_device` libIEC61850) с `-std=c11 -Wall -Wextra -Werror` и `json-c`. Зависимость зафиксирована: `deps/libiec61850.commit = 6e265c54af66ea686453b6d31c4dcce1cf7ad2bd`.

| Файл | Роль |
|---|---|
| `main_runtime.c` | `main()`: CLI (`--config`, `--log-dir`, `--control-dir`, `--duration-seconds`, `--publish-only/--receive-only`, `--check-config`), загрузка конфига, run-id `dev-<pid>-<mono_ms>`, `sigaction(SIGINT/SIGTERM)` → `running=0`, инициализация подсистем, главный цикл 1 мс, cleanup, exit-коды 0/1/2. |
| `device_config.h/.c` | Typed model: `SignalType/BOOLEAN|INT32|FLOAT32`, `SignalConfig`, `StreamConfig`, `DeviceConfig`. Строгий парсер json-c: `SHAPE()` запрещает лишние/недостающие поля, проверяет MAC `01:0c:cd:01:0[01]:xx`, VLAN (в генераторах всегда `false/0/0`), TAL > интервалов, уникальность stream_id/gocb_ref/адреса. Лимиты: 64 потока/сигнала, 1024 интервала, 1 МиБ JSON. `device_config_load/print/free`. |
| `publisher_manager.c/h` | `PublicationRuntime` (`current[]`, `revision`, `schedule`, `attempts`). `publisher_manager_init()` (2 фазы: все DataSet → все publisher'ы), `tick()` (`GoosePublisher_publish()`, `PUBLISH_ATTEMPT`, `publish_schedule_after_send()` с интервалами 20/40/80/160 мс и steady=1000), `publisher_replace_dataset()` (atomic swap, `increaseStNum()`, `revision++`, сброс расписания; уже равные значения — no-op). stNum/sqNum ведёт libIEC61850. |
| `publish_schedule.h` | Header-only `next_due_ms`, `interval_index`; отсчёт от момента **после** отправки. |
| `subscriber_manager.c/h` | Threadless `GooseReceiver` + `GooseSubscriber`, callback `listener()`: isValid → test/ndsCom → confRev → dataset_ref/go_id → TAL != 0 → types → state identity → sequence. Приём только `eth0`, VLAN не поддерживается. `GOOSE_LIVE_RX=1` включает `RX_FRAME_ACCEPTED`. `last_st/last_sq/last_timestamp`, clone только при смене состояния; `epoch++` и переоткрытие слота по TAL. |
| `subscribe_freshness.h` | КА `RX_WAITING → RX_ACTIVE → RX_EXPIRED`; deadline = время приёма + TAL **из кадра**. |
| `device_control.c/h` | Локальный `AF_UNIX/SOCK_DGRAM` (`<control-dir>/dev-<pid>-<ms>.sock`, каталог 0700, socket 0600). Запросы `get` (2 поля) / `set` (5 полей: `stream,id,revision,values`), ответ `{"revision":N,"values":[...]}` или `{"error":...}`. Один датаграмм за итерацию цикла. Ошибки: `revision_conflict`, `wrong_value_count`, `invalid_value`, `unknown_publication`. Изменения **только в памяти процесса**. Клиент — `tools/device_control_client.py`. |
| `device_log.c/h` | Единая строка: `event=… experiment=… device=… run=… stream=… mono_ms=… epoch=… stNum=… sqNum=… detail_truncated=… detail=…\n`. Путь `<GOOSE_LOG_DIR|/opt/goose-device/artifacts/logs>/<exp>/<dev>/<run>.log`, `O_EXCL/O_NOFOLLOW`, 0640, каталоги 0750, `fflush` после события. `GOOSE_LOG_COLOR=auto|always|never` красит **всю строку stdout** (ANSI), в файл — чистый текст. |
| `scripts/run-device`, `runtime-uso-01/02`, `runtime-kc-01` | Обёртки: `goose-device --config /opt/goose-device/generated/<profile>/<device>.json`. |

Главный цикл (`main_runtime.c:69-82`): проверка `device_log_ok()` → монотонные часы → duration → `subscriber_manager_tick()` → `device_control_tick()` → `publisher_manager_tick()` → `nanosleep(1 мс)`. `on_scenario_end` из конфига в C **не исполняется**; `duration_s` из CLI перекрывает конфиг.

## 5. Конфигурации, схемы, генерация

- `configs/project.json` (`goose-unified-base`, exp-007): 3 потока (`uso01.measurements` APPID 1001, `uso02.status` 1002, `kc01.commands` 1003), 3 публикации / 5 подписок. Тайминг 20/40/80/160, steady 1000, TAL 3000 мс.
- `configs/project-multipub.json` (`goose-unified-multipub`, exp-008): тот же набор + `uso01.probe` APPID 1004 (30/60/120/240, steady 500, TAL 2000), 4 публикации / 7 подписок.
- Оба: `duration_s: null`, `on_scenario_end: "continue_exchange"`, VLAN выключен, интерфейс `eth0`.
- `schemas/project.schema.json` — structure project-файла (devices 1..64, streams 1..256, dataset 1..64, `additionalProperties: false`).
- `schemas/device.schema.json` — автономный конфиг устройства версии `0.2` с развёрнутыми `publications[]`/`subscriptions[]`.
- `tools/config_core.py`: `load_json` (≤1 МиБ, без дублей ключей/non-finite), `validate` (schema + бизнес-правила: уникальность stream_id/MAC+APPID/gocb_ref, TAL > интервалов, publisher owns publication, no self-subscription), `canonical_bytes`/`project_hash` (SHA-256 канонического JSON), `device_document`/`expected_files`.
- `generated/{base,multipub}/{uso-01,uso-02,kc-01}.json` + `manifest.json`; создаются `tools/generate_configs.py`, проверяются байт-в-байт `tools/verify_generated.py`.
- Нюанс: схема допускает `duration_s: null`, а C-парсер при наличии узла требует число > 0; генератор оставляет `null` — C-код не разбирает это поле как обязательное число в текущих файлах (проверяй при правке `parse_stream`/`device_config_load`).

## 6. Python-инструменты (`tools/`)

| Файл | Роль |
|---|---|
| `config_core.py`, `generate_configs.py`, `check_config.py`, `verify_generated.py`, `verify_release.py` | Валидация/генерация/верификация конфигов и релиза. Единственная внешняя Python-зависимость — `jsonschema==4.23.0`. |
| `lab_panel.py` (888 строк) | Центральный HTTP-сервис. `ThreadingHTTPServer`,Origin-whitelist/CORS, JSON/размерные ограничения, `Panel` + `handler`. Интегратор почти всех остальных модулей. |
| `goose_gateway_manager.py` | Управление `goose-04`: мост `br-opcua97d5`/`10.97.0.1/24`, endpoint `opc.tcp://10.97.0.1:4840/goose-gateway/`, NodeSet2 (≤8 МиБ/файл), конфиг/pid/log в `<state>/gateway/goose-04`, запуск `python -u gateway_runtime/run_gateway.py`. |
| `gns3_autostart.py` | Каждые 2 с сверяет Docker-контейнеры с `configs/deployment-autostart.json`; запускает `goose-device-live.2` с `GOOSE_LIVE_RX=1 --control-dir /run/goose-device-control`; чинит сеть eth0; пишет `runtime-status.json`. |
| `lab_devices.py` | Реестр устройств: `state/<project>/devices/<node>.json`, `fcntl`-лок, `reserve_device()` (APPID с 1100), `enroll_native_devices()`. |
| `lab_ovs.py` | `ovs-vsctl` через `sudo -n`: снимок Bridge/Port/Interface/Mirror, `revision` = SHA-256 identity, `validate_config`, `apply_bridge` одной транзакцией. Допустимые mode: access/trunk/native-tagged/native-untagged; mirror `goose-panel` с owner `gns3-lab-panel`. |
| `lab_metrics.py` | `TapHistory` (120 с): kbit/s, пакеты/с, дропы/с по счётчикам TAP. |
| `live_link.py`, `live_link_probe.py`, `live_monitor.py` | Мониторинг: SSH-запуск probe на VM, активный run по `/proc/<pid>/fd`, TAP-счётчики, парсинг логов, SVG-карточки GOOSE Monitor в GNS3 (`data-goose-monitor`), GNS3-заметка GOOSE-LIVE. |
| `collect_logs.py` | Сбор `.log` из контейнеров через SSH+`docker cp`, безопасная распаковка tar, `session-<UTC>/collection.json`. |
| `open_wireshark.py` | Открытие живого GNS3 capture (Linux/Windows, `gns3+pcap`). |
| `live_link_probe.py` | Исполняется на VM: `ip -j -s link`, `docker`, tail лога, поиск контейнера `GNS3.<device>.<project>`. |
| `device_control_client.py` | UNIX DGRAM-клиент команды DataSet изнутри контейнера (stdin → stdout). |

### HTTP API панели (точные маршруты, `tools/lab_panel.py:708-732`)

| Метод | Путь | Действие |
|---|---|---|
| GET | `/panel/<project>/map` | `map_telemetry()` — узлы, TAP, скорости, wire-datasets, фильтры линий. |
| GET | `/panel/<project>/metrics?link=<id>` | `metrics()` — история 120 с. |
| GET | `/panel/<project>/streams` | Каталог публикаций + template `uso-02`. |
| POST | `/panel/<project>/devices` | `add_device()` — создать Docker-узел. |
| POST | `/panel/<project>/node/<id>/topology` | start/stop/reload, `apply_config`, adapters. |
| POST | `/panel/<project>/node/<id>/ovs` | Применить OVS config + revision (≤64 КиБ). |
| POST | `/panel/<project>/link/<id>/capture` | Старт GNS3 capture (`{}`). |
| GET | `/panel/<project>/link/<id>/pcap` | Скачивание PCAP. |
| GET/POST | `/panel/<project>/node/<id>/dataset?stream=…` | Чтение/запись DataSet (≤8 КиБ). |
| GET/POST | `/panel/<project>/node/<id>/gateway` | Статус и команды шлюза (до 12 МиБ для NodeSet2). |
| GET/POST | `/panel/<project>/{node\|link}/<id>` | Текущее состояние + draft / сохранение draft (≤1 МиБ). |

Состояние: на диске `state/<project>/{node,link}-<id>.json` (`revision`,`config`), `devices/<uuid>.json`, `runtime-status.json`, `gateway/goose-04/*`; в памяти — кэши с TTL (карта 1 с, статус 25 с), `TapHistory`, `WireDatasets` (daemon-поток `dumpcap | tshark`). auth/token нет — защита через Origin и loopback-прослушивание.

### Ключевые методы `Panel`

`draft()`/`current()` — atomic черновики; `validate_draft()` (device/ovs/link); `apply_device_draft()` — только stopped-узел, проверка глобальной уникальности stream_id и (appid,MAC), запись конфига на следующий запуск; `change_node()`, `add_device()`, `configure_ovs()`; `map_telemetry()`, `node_statuses()`, `metrics()`; `dataset_command()` → `runtime_command()` → `device_control_client.py` внутри контейнера; `gateway_node()`/`gateway_command()` — жёсткая проверка, что узел === `goose-04` и поток `goose-04.status` имеет APPID 1100 / MAC `01:0C:CD:01:00:12` / gocb_ref `goose-04/LLN0$GO$gcbStatus` / conf_rev 1 / dataset `[status_1,status_2]`.

## 7. Шлюз `gateway_runtime/` (GOOSE → OPC UA)

Точка входа `run_gateway.py` → `goose_gateway.app.main()`. Запускается менеджером из `cwd=gateway_runtime`, не в git (следи за этим при клонировании).

- `goose_common/ber.py` — минимальный ASN.1 BER (однобайтные теги, definite length): `encode_tlv`, `encode_integer`, `read_tlv`, `iter_tlvs`, `BerError`.
- `goose_common/data_types.py` — `SignalType` (BOOLEAN, DBPOS, BITSTRING, QUALITY, INT32/UINT32, FLOAT32/64, STRUCTURE, ARRAY, OCTET/VISIBLE_STRING, UTC/BINARY_TIME), `Signal`, `DecodedValue`, `normalize_value`, `encode_signal`/`decode_data`, UTC-time/quality.
- `goose_common/goose_codec.py` — EtherType `0x88B8`, VLAN `0x8100`, GOOSE PDU tag `0x61`, `GoosePdu`, `GooseMessage`, `build_ethernet_frame`, `parse_ethernet_frame`, multicast `01:0C:CD:01:00:00…01:01:FF`.
- `goose_common/pcap.py` — свой PCAP-кодек (micro/nano, оба endian), `PcapWriter`/`read_pcap`; `dpkt` не используется.
- `goose_common/config.py` — конфиг публикатора (`PublisherConfig`), переиспользуется шлюзом через `subscription_from_publisher()`.
- `goose_common/console.py` — только UTF-8 консоли (не цвета).
- `goose_gateway/config.py` — `format: "goose-gateway"`, v1: `capture`, `supervision.ttl_margin_ms`, `auto_discover`, `opcua{endpoint, namespace_uri, root_folder GOOSE, security_policies, users, nodeset_files}`, `subscriptions[]`. `load_gateway_config`, `config_from_dict`, `validate`, `hash_password`, `safe_node_name`.
- `goose_gateway/core.py` — `StreamState.process(msg, now)`: sqNum-gap → `LostFrames`, смена stNum → `StateChanges`, повтор с тем же stNum обновляет только Status, Quality-linked SignalCode, deadline = TAL + margin; `Dispatcher.find()` и auto-discover. 20_STATUS_VARIABLES.
- `goose_gateway/mapping.py` — `flatten`/`signal_values` (структура `{value,q,t}` → один узел), `convert`/`convert_dynamic`, `quality_status`, `combine_status`, таблица SignalType → OPC UA тип; **без asyncua**.
- `goose_gateway/receiver.py` — `NetworkSource` (scapy `L2listen`, BPF `ether proto 0x88b8 or (vlan and …)`, RAW-сокет) и `PcapSource` (重建 интервалов); колбэк в отдельном потоке → `app._on_frame`.
- `goose_gateway/opcua_server.py` — единственный модуль с `asyncua`; `GatewayServer.start()` грузит NodeSet2 (`XmlImporter`, DI → strict=False), регистрирует namespace, дерево `GOOSE/<stream>/{Status,DataSet}/<name>` со стабильными строковыми NodeId; `apply()` пишет значения + StatusCode + timestamps; `mark_offline()` ставит последнее значение с `BAD_COMMUNICATION_ERROR`.
- `goose_gateway/app.py` — CLI (`--config`, `--publisher-config`, `--iface`, `--pcap`, `--loop`, `--speed`, `--endpoint`, `--auto-discover`, `--no-bpf`, `--list-ifaces`, `--hash-password`, `--log-level`, `--status-period`), `Gateway.run()`: `asyncio.Queue(10000)`, consumer/supervisor(50 мс)/stop, SIGINT/SIGTERM → `stop.set`.
- `goose_sender/transport.py` — отправка GOOSE (часть 1/тесты/эмуляция): `ScapyTransport`, `PcapTransport`, `MemoryTransport`, `permission_hint`, `list_interfaces`. В самом шлюзе используется только `permission_hint()` и `--list-ifaces`.

Зависимости ставятся отдельно в `/opt/goose-gateway-venv`: `asyncua>=1.1.5`, `scapy>=2.5.0` (`deploy_lab.py:187-190`); проверка менеджера — `import asyncua, scapy`.

## 8. Frontend (`assets/panel/panel.js`, `panel.css`)

IIFE, `"use strict"`; endpoint берется из `document.currentScript.dataset.panelApi` (по умолчанию `http://127.0.0.1:3082`), project_id — из URL GNS3 Web. В конце — `refreshMap()`.

- Карта: `refreshMap()` опрашивает `/map` каждые 1500 мс; `drawLinkLabels` (зона наведения 18 px), `drawNodeStatuses`, `layoutLabels`, SVG-坐标 через `getScreenCTM`.
- Карточки: `openPanel(project, kind, id, configure, layout)` — `device`/`ovs`/`link`; `mountCard`, `positionPanel`, `saveCards/loadCards` (localStorage `goose-lab-cards:<uuid>`), `closeCard`, `showView`, `showTopology`, `changeTopology`.
- Редактор: `renderDraft`, `renderDataset`, `runDatasetCommand`, `ovsOperation`, `submit(validateOnly)`, JSON/form переключение с `validate_only`.
- Шлюз в UI: `renderGateway`, `gatewayRun`, `fileBase64` (чанки 32768, лимит 8 МиБ).
- Захват: `POST /capture`, `GET /pcap`, `gns3+pcap://…` для Wireshark.
- Графики: `openGraphs`/`drawTraffic`, `/metrics`, окна 30/60/120 с, каждые 2000 мс.
- Над схемой: `setupAddDevice` — «+ GOOSE», «Конфигурация», «+ График».
- Глобальные обработчики: dblclick по `g.node/g.link`, wheel+Ctrl → Zoom, pan при mousedown на пустом полотне, contextmenu линии.
- `panel.css` — наложения на SVG, карточки, формы, графики, block gateway, тёмная тема. `assets/symbols/goose-plc.svg` — иконка узла.

## 9. Развёртывание (`scripts/`)

`deploy_lab.py` (342 строки) — root-only, `mutually_exclusive_group(required=True)`:
`--create NAME` / `--project UUID` (или скрытые `--network`, `--gateway-network`, `--ensure-taps`).
Прочие: `--bridge`, `--ovs-node`, `--gns3` (default `http://127.0.0.1:80`), `--origin` (`http://127.0.0.1:3081`), `--panel-url` (`http://127.0.0.1:3082`), `--listen` (`127.0.0.1`), `--port` (`8089`), `--user` (`gns3`), `--web-root`, `--symbols-dir`, `--skip-build`, `--check`.

Порядок: root-проверка → `verify_release.py` → `which` + `systemctl is-active` + `api(/v2/version)` → поиск web-root → `bind_topology` → (если `--check` → `DEPLOY_PREFLIGHT_OK`) → `docker build` → symbols → `create_topology` → `install_services`.

`create_topology`: `suffix=sha256(name)[:8]`, `bridge=br-g<suffix>`, TAP `tap-<suffix>0..2`, cloud `OVS` + 3 docker-узла (`POSITIONS`: uso-01 (-380,-150), uso-02 (-380,150), kc-01 (380,0)), линии adapter 0/port 0 → ports 0..2.

`install_services`: копирует все файлы из манифеста в `/opt/gns3-lab-panel`; venv панели (`jsonschema`), venv шлюза (`asyncua`,`scapy`); создаёт `configs/deployment-autostart.json`; юниты `gns3-goose-network`, `gns3-opcua-network`, `gns3-goose-taps` (oneshot), drop-in `deployment.conf` для `gns3-lab-panel.service` и `gns3-goose-autostart.service`; `web_assets()` встраивает `<link …gns3-lab-panel.css>` и `<script …gns3-lab-panel.js data-panel-api=…>` перед `</body>` (сохраняет `original-index.html`); извлекает бинарник `goose-device-live.2` из образа через `install-goose-autostart.sh`.

Юниты в `scripts/`: `gns3-lab-panel.service` (panel.py), `gns3-goose-autostart.service` (autostart.py), `gns3-goose-monitor.service` (live_monitor.py из `/opt/goose-goose-monitor`), все `User=gns3`, `Restart=on-failure`.

Dockerfile: `debian:bookworm-slim` → build-essential/git/json-c/iproute2/tcpdump/python3-venv → kлонирование libIEC61850 по фиксированному коммиту → `make` → сборка `goose-device` → `COPY . .` → unittest + verify_generated + `test_timers.c` + 6 x `--check-config` → `CMD ["/bin/bash"]`.

## 10. Тесты и документация

`tests/`: `test_project.py` (32 — конфиги, schema, хэши, byte-идентичность generated, C-таймеры), `test_console_color.py` (19), `test_file_logging.py` (10), `test_logging.py` (8), `test_live_link.py` (7), `test_live_monitor.py` (3), `test_collector.py` (4). C-драйверы: `log_driver.c`, `file_log_driver.c`, `test_timers.c`. C-тесты требуют компилятора и пропускаются без него.

`docs/01…09` — см. оглавление в самих файлах; самые полезные: `02_architecture_and_limits.md` (владение объектами, таймеры, границы валидации), `04_logging.md`/`05_file_logging.md` (формат строк и путь файла), `06_live_link.md` (живой индикатор), `07_lab_panel.md` (сценарии оператора), `08_project_overview.md` (обзор и 5 ограничений), `09_deployment.md` (установка/диагностика). `docs/VERIFICATION.json` — текущие PASS/NOT RUN.

`tools/kits/`: `console-color-kit*`, `file-logging-kit` — архив уже применённых патчей (не редактировать как активный код, но удалять нельзя без пересчёта манифеста); `log-import-core` — живой прототип разбора логов/дедупликации (код вне runtime).

## 11. Куда править (частые задачи)

| Задача | Файл(ы) |
|---|---|
| Новое поле/правило в конфиге устройства | `schemas/*.json` → `tools/config_core.py` → `src/device/device_config.c` → регенерация `generated/*` → `verify_generated.py` |
| Изменить поведение GOOSE.pub/sub, stNum/TAL | `src/device/publisher_manager.c`, `subscriber_manager.c`, `publish_schedule.h`, `subscribe_freshness.h` |
| Команда изменения DataSet | `src/device/device_control.c` + `tools/device_control_client.py` + `tools/lab_panel.py:dataset_command()` |
| Формат лога/цвет | `src/device/device_log.c`, `tools/collect_logs.py`, `tests/test_logging.py`, `tests/test_console_color.py` |
| HTTP endpoint/безопасность панели | `tools/lab_panel.py:handler/process/Panel` + `assets/panel/panel.js` |
| Настройка OVS | `tools/lab_ovs.py`, `tools/lab_panel.py:configure_ovs()` |
| Запуск узлов/сеть GNS3 | `tools/gns3_autostart.py`, `scripts/deploy_lab.py`, systemd-юниты |
| Графики/метрики | `tools/lab_metrics.py`, `tools/live_link.py`, `assets/panel/panel.js:openGraphs()` |
| Захват/Wireshark | `tools/lab_panel.py:start_capture()`, `tools/open_wireshark.py` |
| Шлюз GOOSE→OPC UA | `gateway_runtime/goose_gateway/*`, `tools/goose_gateway_manager.py` |
| Новая иконка/стиль UI | `assets/symbols/`, `assets/panel/panel.css` |
| Содержимое поставки/версия | `VERSION`, `RELEASE_MANIFEST.json` (пересчитать), `docs/`, `изменения.txt` |

## 12. Важные инварианты (не ломать)

- Публикация принадлежит своему `device_id`; подписка на самого себя запрещена; stream_id, `gocb_ref`, пара `(MAC, APPID)` уникальны.
- GOOSE идёт только через `eth0`; VLAN в приёмнике C не поддерживается; конфиговый TAL > всех интервалов повторной передачи.
- `revision` в черновике/наборе DataSet — optimistic concurrency; при несовпадении команда `set` отвергается.
- `set` меняет только значения в памяти; структуру публикаций меняет черновик + Stop → Apply Config → Start.
- Все времена — `CLOCK_MONOTONIC`, мс. Сигналы только выставляют флаг, вся работа — в цикле.
- Панель обслуживает **один проект GNS3**; origin должен быть разрешён; API не имеет собственной аутентификации.
- При любом изменении файлов из `RELEASE_MANIFEST.json` манифест должен быть обновлён, иначе развёртывание и проверки откажутся работать.
