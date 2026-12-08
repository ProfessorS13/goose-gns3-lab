# Развёртывание GOOSE Lab на другой машине

Этот комплект поднимает проект `goose-nps-cascade-dev` в отдельной GNS3 VM. КЦ публикует два потока GOOSE для трёх УСО. В комплект входят схема с семью узлами, конфигурации устройств и портов, сценарий «НПС — контроль Val/q/t», веб-панель, генератор фона и средства проверки. Первый запуск собирает образ, восстанавливает сеть и запускает пять контейнеров. Фон при этом выключен.

### 1. Подготовьте ВМ на новом хосте

Нужны хост x86-64 с включённым AMD-V или Intel VT-x, VirtualBox и свободное место под диски ВМ, Docker и снимок. Для начала выделите 4 vCPU и 8 ГиБ ОЗУ. Для проверки совместимости использовалась отдельная ВМ с 3 vCPU и 4 ГиБ ОЗУ. Скорость работы под нагрузкой зависит от хоста.

Скачайте архив **GNS3.VM.VirtualBox.2.2.61.zip**. Его размер — 855 777 997 байт. Установщик сверяет исходные файлы этой версии GNS3 при подключении веб-панели. [Официальный выпуск GNS3 2.2.61](https://github.com/GNS3/gns3-gui/releases/tag/v2.2.61) · [Скачать архив VirtualBox](https://github.com/GNS3/gns3-gui/releases/download/v2.2.61/GNS3.VM.VirtualBox.2.2.61.zip)

На Windows откройте PowerShell в каталоге со скачанным архивом. Потребуются свободные порты `24631` и `24632` и свободное имя ВМ `GOOSE Cascade Portable`. Пример использует NAT на первом адаптере. Входящие SSH и HTTP доступны только через loopback хоста. Второй адаптер выключен.

```powershell
$zip = '.\GNS3.VM.VirtualBox.2.2.61.zip'
$sha = '7d21999cbd85ac27b30036de03598ae24aefa71dbef2f27cb9a1bd21a7f74e55'
if ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ne $sha) { throw 'SHA-256 архива GNS3 не совпал' }
Expand-Archive -LiteralPath $zip -DestinationPath '.\gns3-2.2.61'

$vbox = Join-Path $env:ProgramFiles 'Oracle\VirtualBox\VBoxManage.exe'
$vm = 'GOOSE Cascade Portable'
& $vbox import '.\gns3-2.2.61\GNS3 VM.ova' --vsys 0 --vmname $vm
if ($LASTEXITCODE) { throw 'Ошибка импорта ВМ' }
& $vbox modifyvm $vm --cpus 4 --memory 8192 --nic1 nat --cable-connected1 on --nic2 none --nat-pf1 'goose-ssh,tcp,127.0.0.1,24631,,22' --nat-pf1 'goose-web,tcp,127.0.0.1,24632,,80'
if ($LASTEXITCODE) { throw 'Проверьте сетевые адаптеры и пробросы портов' }
& $vbox snapshot $vm take 'before-goose-install'
if ($LASTEXITCODE) { throw 'Снимок до установки не создан' }
& $vbox startvm $vm --type gui
```

Дождитесь загрузки гостевой ОС. Проверьте с хоста GNS3 API и SSH. Реквизиты пользователя `gns3` задаются в гостевой ВМ. При первом подключении SSH сверяйте отпечаток ключа с `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` в консоли гостя.

```powershell
Invoke-RestMethod 'http://127.0.0.1:24632/v2/version' | Select-Object version
ssh -p 24631 gns3@127.0.0.1
```

### 2. Установите зависимости в гостевой ОС

Выполните по SSH внутри ВМ. Штатный образ содержит пользователя `gns3`, Docker, uBridge, GNS3 Server 2.2.61 и его Python-окружение. Гостю нужен системный Python ≥ 3.11. В проверенном официальном образе Ubuntu 26.04 системный Python и Python GNS3 имеют версию 3.14.4.

```bash
sudo apt-get update
sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y git ca-certificates openvswitch-switch iproute2 ethtool tcpdump tshark
sudo systemctl enable --now openvswitch-switch
systemctl is-active gns3 docker openvswitch-switch
docker info --format '{{.ServerVersion}}'
curl -fsS http://127.0.0.1:80/v2/projects
```

Три службы должны ответить `active`. На свежей ВМ список проектов пуст (`[]`). Комплект ожидает штатные права служебного пользователя на Docker, OVS, tc и захват трафика. Установка расширений GNS3 проверяет права пользователя `gns3` и сохраняет оригиналы файлов Web и Cloud перед заменой. При первой сборке гостю нужен доступ к GitHub, Docker Hub и репозиториям пакетов Ubuntu и Debian.

### 3. Доставьте файлы и запустите каскад

Готовый архив для копирования в гостевую систему лежит в этой ветке вместе с контрольной суммой. После скачивания перейдите к командам `scp` и распаковки ниже. [Скачать goose-cascade.tar.gz](https://raw.githubusercontent.com/ProfessorS13/goose-gns3-lab/refs/heads/deploy/portable-nps-cascade/deploy/cascade/download/goose-cascade.tar.gz) · [SHA-256 архива](https://raw.githubusercontent.com/ProfessorS13/goose-gns3-lab/refs/heads/deploy/portable-nps-cascade/deploy/cascade/download/goose-cascade.tar.gz.sha256)

**Быстрый способ — клонировать ветку внутри ВМ.** Следующие команды выполняет `gns3` в SSH-сеансе.

```bash
cd ~
git clone --branch deploy/portable-nps-cascade --single-branch https://github.com/ProfessorS13/goose-gns3-lab.git goose-cascade
cd ~/goose-cascade
git rev-parse HEAD
```

**Для передачи только комплекта установки** соберите архив на хосте из чистого checkout нужного коммита этой ветки. В PowerShell выполните команды ниже из корня репозитория. `bundle.py` помещает в архив файлы по манифесту. Сохраните SHA коммита и архива рядом с результатами установки.

```powershell
git rev-parse HEAD
python -B deploy/cascade/bundle.py ..\goose-cascade.tar.gz
Get-FileHash ..\goose-cascade.tar.gz -Algorithm SHA256
scp -P 24631 ..\goose-cascade.tar.gz gns3@127.0.0.1:~/goose-cascade.tar.gz
```

Для этого способа в госте сравните `sha256sum ~/goose-cascade.tar.gz` с выводом PowerShell. Распакуйте архив в новый каталог командой `mkdir ~/goose-cascade && tar -xzf ~/goose-cascade.tar.gz -C ~/goose-cascade`.

**Установка одинакова для обоих способов.** Выполните в госте при закрытых проектах GNS3 и пустом выводе `docker ps -q`. Указанный `--origin` — точный адрес, по которому оператор откроет панель в браузере хоста.

```bash
cd ~/goose-cascade
python3 -B deploy/cascade/install.py --check-files
sudo python3 -B deploy/cascade/install.py --install --origin http://127.0.0.1:24632
```

Первая команда должна вывести `CASCADE_FILES_OK`. Вторая устанавливает файлы в `/opt/gns3-lab-panel`, регистрирует проект в `/opt/gns3/projects`, восстанавливает два моста OVS, межмостовой veth и семь рабочих выходов, запускает проектные службы и узлы. В конце установки скрипт ожидает готовности каскада и печатает JSON с результатом проверки. Успех — код выхода 0 и `"passed": true`.

Для GNS3 создаются два локальных тега одного собранного образа — `goose-device:0.3.2-live.2` и `goose-lab-background:step3`. ELF устройства собирается с закреплённой ревизией libIEC61850 и проверяется в каждом работающем устройстве. ELF генератора включён в архив, его ожидаемый SHA-256 — `c05a041c67f0828b663098cbcc93989fbab4aa3bb010578f53b1db8574ba6596`. Версии пакетов Debian могут повлиять на хеш вновь собранного ELF устройства. При передаче готового связанного ELF или Docker-образа учитывайте условия GPLv3 или коммерческой лицензии libIEC61850. [Сборка образов](runtime/README.md) · [Лицензии компонентов](../../LICENSE-NOTICE.md)

### 4. Откройте панель и проверьте готовность

В браузере хоста откройте карту, нажмите **GOOSE Lab** и выберите **Настройка стенда**. Если браузер сначала предлагает выбрать сервер, откройте проект `goose-nps-cascade-dev` в списке GNS3 Web. [Карта каскада](http://127.0.0.1:24632/static/web-ui/server/1/project/0cb5c3a1-2e64-4c1a-96df-1f4ad795c15d) · [Список проектов GNS3 Web](http://127.0.0.1:24632/static/web-ui/bundled)

Повторная проверка читает состояние ВМ и в течение 120 секунд ждёт телеметрию. Она доступна независимо от браузера и не запускает сценарий. Команды ниже выполняются в госте.

```bash
cd ~/goose-cascade
sudo python3 -B deploy/cascade/verify.py --wait 120 --origin http://127.0.0.1:24632
```

Проверка сравнивает стенд с конфигурацией поставки. Если оператор изменил скорость порта или DataSet, квитанция укажет на расхождение с этим эталоном.

| Что проверить в JSON | Штатное состояние |
|---|---|
| `opened_projects`, `nodes`, `containers` | Открыт один проект. На схеме семь узлов. Работают пять контейнеров — `kc-01`, `uso-01`, `uso-02`, `uso-03`, `bg-01`. |
| `background`, `ingress` | Фон в состоянии `idle`, веб-панель доступна. |
| `ports` | Семь рабочих выходов с `verified: true`, в том числе `tap-nps-far` и `tap-nps-near`. На шести выходах 100 Мбит/с. Сохранённое исключение на УСО-1 — `tap-0cb5c3a12e0`, 10 Мбит/с. |
| `devices`, `subscriptions` | Проверены четыре процесса устройств. Для `kc01.commands` и `kc01.process` на каждом УСО активна подписка, значения DataSet совпадают, возраст последнего кадра меньше TAL. Всего шесть подписок. |

После штатного выключения или закрытия проекта восстановите работу одной командой. Она сверит состав узлов, запустит остановленные контейнеры и выполнит проверку готовности.

```bash
cd ~/goose-cascade
sudo python3 -B deploy/cascade/install.py --start --origin http://127.0.0.1:24632
```

### Если запуск прервался

| Симптом | Что проверить |
|---|---|
| HTTP или SSH недоступны | Проверьте в консоли ВМ загрузку ОС; на хосте выполните `VBoxManage showvminfo "GOOSE Cascade Portable"` и сверьте пары портов `24632 → 80`, `24631 → 22`. |
| Карта открывается, панель отвечает HTTP 403 | Откройте именно `http://127.0.0.1:24632`. Браузер должен передавать тот же Host/Origin, который был указан при установке. |
| Ошибка SHA-256, занятый проект, тег образа, мост или иной файл | Сохраните имя конфликтующего объекта из сообщения. Проверьте чистоту checkout, SHA архива, имя и адрес ВМ. Для повторной установки с другими входными данными используйте снимок чистой ВМ. |
| Ошибка Docker build или неполная установка | Проверьте доступ из гостя к реестру Docker, GitHub и зеркалам пакетов. После устранения причины повторите `--install` из того же комплекта с теми же параметрами. |
| Проверка вернула `"passed": false` | Поле `error` показывает первый невыполненный критерий. Посмотрите журнал служб и повторите `verify.py --wait 120` с тем же `--origin`. |

```bash
sudo journalctl -b -n 100 --no-pager -u gns3.service -u gns3-lab-panel.service \
  -u gns3-goose-network-0cb5c3a1-2e64-4c1a-96df-1f4ad795c15d.service \
  -u gns3-goose-autostart-0cb5c3a1-2e64-4c1a-96df-1f4ad795c15d.service
```

**Возврат к чистой ВМ.** Сохраните нужные результаты и настройки вне гостя. Восстановление снимка отменяет изменения виртуальных дисков после его создания, включая полученные результаты. Штатно выключите гостя командой `sudo poweroff`, дождитесь состояния **Powered Off**. На хосте восстановите снимок именно новой ВМ командой `VBoxManage snapshot "GOOSE Cascade Portable" restore "before-goose-install"`. Затем включите ВМ и повторите установку с шага 2.
