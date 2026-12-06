# Шаблон GNS3 для GOOSE поверх PRP

На `GNS3 VM GOOSE Dev` на основе этого шаблона развёрнут отдельный проект `goose-prp-dev`. [Как открыть и проверить живую схему](22_goose_prp_gns3.md)

В выделенной схеме КЦ публикует `kc01.commands`, а три УСО подписаны на него. У каждого контейнера `eth0` подключён к LAN A, а `eth1` к LAN B. У LAN отдельные мосты OVS без общей линии или родительского моста. Приложение использует `prp0`, дублирование кадров и удаление дубликатов выполняет Linux. В этом шаблоне GNS3 связывает контейнеры и OVS через Cloud/TAP; подключение прямыми портами OVS в отдельном стенде даёт другой измеряемый путь. [Шаблон](../configs/topologies/prp-1kc-3uso.json) · [Адаптеры GNS3 Docker 2.2.61](https://github.com/GNS3/gns3-server/blob/v2.2.61/gns3server/compute/docker/docker_vm.py) · [Параметры PRP в iproute2](https://github.com/iproute2/iproute2/blob/main/ip/iplink_hsr.c)

## Подготовка

```console
python -B tools/goose_prp_topology.py --project-name goose-prp-dev > prp-plan.json
python -B tools/goose_prp_topology.py --project-name goose-prp-dev --application-project > prp-devices.json
python -B tools/generate_configs.py prp-devices.json --output generated/prp-dev
```

При необходимости передайте `--image` и `--compute-id` для образа и вычислителя выделенного стенда. По умолчанию используется `goose-device:<VERSION>` и `local`. Имя отдельного проекта начинается с `goose-prp-`. Из него выводятся имена обоих мостов и восьми TAP. Другой экземпляр схемы получает своё имя.

`prp-plan.json` содержит тела запросов на создание проекта и узлов, ожидаемые порты OVS и пары адаптеров. В телах запросов на создание линий замените поле `node` на `node_id` с UUID созданного узла. Порядок подготовки выделенной схемы:

1. Запишите свежий инвентарь в JSON. Поле `projects` содержит ответ `GET /v2/projects`. Поле `linux_links` содержит массив из `ip -j link show` на вычислителе. В `ovs_names` сохраните единый массив имён из `ovs-vsctl list-br` и таблиц `Port` и `Interface` OVSDB.
2. Сгенерируйте план с `--check-new inventory.json`. По данным снимка проверяется, свободны ли имя проекта, имена мостов и TAP. Применяйте план к новому проекту сразу после сбора инвентаря.
3. Создайте два самостоятельных моста OVS и по четыре TAP под пользователем GNS3 для каждого моста. Используйте состав `networks`, каждый TAP служит одному контейнеру. Создайте проект и узлы по плану, затем линии по назначению адаптеров.
4. Запустите узлы. Выполните команды из `device_setup` в сетевом namespace каждого контейнера после появления `eth0` и `eth1`. Приложению передайте сгенерированные конфигурации с `prp0` после успешного preflight.

Генератор читает локальные JSON и печатает результат. Сбор инвентаря, создание стенда, запуск GOOSE и проверка обмена выполняются отдельно.

Перед опытом с исходным VID 0 и PCP 4 настройте порты обеих LAN на сохранение приоритетного тега. В базовом профиле прямого соединения задано `other_config:priority-tags=if-nonzero`. Подтвердите VID и PCP по захвату на выходе обоих мостов. [Параметр OVS](https://github.com/openvswitch/ovs/blob/v3.7.1/vswitchd/vswitch.xml)

## Preflight выделенной схемы

```console
python -B tools/goose_prp_topology.py --project-name goose-prp-dev --verify snapshot.json
```

Укажите то же имя, образ и compute ID, что использовали для плана. Снимок содержит следующие поля.

| Поле | Первичные данные |
| --- | --- |
| `project` | Объект из `GET /v2/projects/{project_id}` |
| `nodes` и `links` | Массивы из одноимённых ресурсов под `/v2/projects/{project_id}` |
| `bridge_ports` | Имя моста → массив имён из `ovs-vsctl list-ports <мост>` |
| `bridge_parents` | Имя моста → строка из `ovs-vsctl br-to-parent <мост>`. У самостоятельного моста она совпадает с его именем. [Руководство OVS 3.7.1](https://github.com/openvswitch/ovs/blob/v3.7.1/utilities/ovs-vsctl.8.in) |
| `ovs_ofports` | Имя TAP → целое число из `ovs-vsctl get Interface <TAP> ofport` |
| `device_links` | ID устройства → массив из `ip -j -d link show` в сетевом namespace контейнера |
| `device_configs` | ID устройства → JSON конфигурации, передаваемой процессу GOOSE |

Успешная проверка подтверждает запуск контейнеров, восемь линий GNS3, состав двух выделенных мостов, номера портов OpenFlow, carrier на обоих путях каждого узла и привязку приложения к Linux PRP. Для проверки доставки нужны реальные кадры на обоих путях и RX приложения при отключении каждой LAN. Повторите preflight после перезапуска контейнера или пересоздания TAP.

## Интеграция с панелью

Для отдельного проекта `project_contexts()` загружает профиль по UUID из `configs/projects.d` или `--additional-projects`. Профиль назначает основной мост через `ovs_node` и `bridge`. `Panel.create_switch()` регистрирует дополнительные мосты проекта, а `Panel.switch_bridge()` разрешает их UUID в имена OVS. Для PRP этот профиль нужно дополнить назначениями LAN A/B и описанием обоих интерфейсов на устройство. [Панель](../tools/lab_panel.py)

`Panel.apply_device_draft()` разрешает только `eth0`. `Panel.prepare_experiment()` ожидает одну линию на основном мосту, а `Panel.delivery_pairs()` берёт адаптер 0. Для PRP здесь нужны обе линии для сетевых метрик и одна пара издатель–подписчик для доставки приложению. `ScenarioRuns.capture()` отбирает TAP основного моста. Общий PCAPNG для PRP должен отличать точки обеих LAN и логический приём. `gns3_autostart.interface_flags()` и `recover_network()` проверяют только первый адаптер. Перед запуском GOOSE нужно проверять оба физических порта и восстанавливать `prp0` при замене network namespace. [Панель](../tools/lab_panel.py) · [Запись прогона](../tools/scenario_lifecycle.py) · [Автозапуск](../tools/gns3_autostart.py)

Для независимо создаваемой схемы используйте новый UUID из `POST /v2/projects` и операции внутри этого UUID. `scripts/deploy_lab.py` рассчитан на одно подключение к OVS и при установке перезапускает общий сервис панели. Для испытаний интерфейса PRP потребуется отдельный экземпляр панели с собственными `--root`, `--state` и `--port`. [Создание проекта GNS3 2.2.61](https://github.com/GNS3/gns3-server/blob/v2.2.61/gns3server/handlers/api/controller/project_handler.py#L57) · [Текущий установщик](../scripts/deploy_lab.py)

### Прямые порты OVS

В штатном API GNS3 2.2.61 Docker NIO принимает только `nio_udp`, а Cloud подключает TAP через uBridge. Для отдельного пилота с прямым подключением проект GNS3 может управлять узлами и их консолями. Схема API позволяет указать Docker-узлам `adapters: 0`. Тогда механизм подготовки создаёт собственные мосты OVS на ВМ и соединяет их veth с namespace контейнера, где создаётся `prp0`. Связь идентифицируется по UUID проекта и узла, ID и текущему PID контейнера. На карте такие линии могут отображаться как аннотации. Управление их состоянием и захват выполняет механизм подготовки и измерения. Перед интеграцией необходимо проверить start/stop/restart на новой схеме с нулём адаптеров. [Схема Docker](https://github.com/GNS3/gns3-server/blob/v2.2.61/gns3server/schemas/docker.py#L79) · [Docker NIO](https://github.com/GNS3/gns3-server/blob/v2.2.61/gns3server/handlers/api/compute/docker_handler.py#L206) · [Cloud TAP](https://github.com/GNS3/gns3-server/blob/v2.2.61/gns3server/compute/builtin/nodes/cloud.py#L279)
