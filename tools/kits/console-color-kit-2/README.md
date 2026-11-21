# Цвет всей строки: 0.3.2-color.1 → 0.3.2-color.2

## Назначение

Локальная доработка поверх установленного 0.3.2-color.1. Окрашивается вся строка stdout: event, идентификаторы, время, последовательность, detail. Сброс цвета перед переводом строки. Исходная строка файлового журнала не меняется.

Цвета:
- PUBLISH_ATTEMPT: 94, ярко-синий;
- MESSAGE_RECEIVED: 96, ярко-бирюзовый;
- STATE_ACCEPTED: 32, зелёный;
- EXPIRED, MESSAGE_REJECTED: 33, жёлтый;
- ERROR: 31, красный;
- PUBLICATION_SUMMARY, SUBSCRIPTION_SUMMARY: 35, пурпурный;
- LOG_OPENED, CONFIG_ACCEPTED, DEVICE_STARTING, DEVICE_STARTED, DEVICE_STOPPED: 36, голубой;
- все остальные события: 37, светло-серый (зависит от палитры терминала).

Режимы GOOSE_LOG_COLOR и NO_COLOR не меняются. Не создаются новые события. Если событие восстановления имеет другое имя, пока применяется общий цвет 37 — оно не переименовывается и не имитируется.

Прямые диагностики stderr вне device_log_event остаются без нового оформления. Подсветка ввода Bash и приглашение оболочки не изменяются.

Установщик проверяет манифест color.1 и точный предыдущий код вспомогательных функций. Изменяет только src/device/device_log.c, Dockerfile, tests/test_console_color.py, RELEASE_MANIFEST.json. Сохраняет резервную копию, историю local_patch и выполняет откат файлов при ошибке записи/последующей проверки. Не обновляет VERSION и исходные метаданные полного выпуска: это локальная development-доработка. Число файлов манифеста не изменяется.

## Размещение на Windows

Сохранить ZIP в artifacts\packages\console-color-kit-2.zip внутри проекта. Распаковать в tools\kits\console-color-kit-2. Старый tools\kits\console-color-kit сохранить.

Все следующие PowerShell-команды выполняются из корня goose-device_0.3.1:

```powershell
Expand-Archive -LiteralPath '.\artifacts\packages\console-color-kit-2.zip' -DestinationPath '.\tools\kits\console-color-kit-2'
$Py = '..\goose-device_0.3.0\.venv\Scripts\python.exe'
& $Py .\tools\verify_release.py
& $Py .\tools\kits\console-color-kit-2\install_console_color.py --project .
```

Ожидается CHECK_ONLY: no project files changed. Любая ошибка — остановиться. После успешной проверки:

```powershell
& $Py .\tools\kits\console-color-kit-2\install_console_color.py --project . --apply
& $Py .\tools\verify_release.py
```

Проверять код завершения каждой команды. Ожидается PATCH_APPLIED: 0.3.2-color.2 и RELEASE_INTEGRITY_OK files=62 для текущего проекта.

Полный набор тестов: на время запуска установить GOOSE_LOG_COLOR=never и затем вернуть предыдущее значение. Новые тесты сами задают режимы. Без C-компилятора на Windows C-классы пропускаются; это не проверка C-кода. Linux/Docker обязателен.

## Упаковка и передача

```powershell
& $Py .\tools\kits\console-color-kit-2\package_project.py --project .
scp .\artifacts\packages\goose-device-0.3.2-color.2.zip gns3@192.168.56.104:~/goose-stand/development/
ssh gns3@192.168.56.104
```

Использовать фактический адрес ВМ. Упаковщик включает только файлы манифеста, сам манифест и .dockerignore. Комплекты, резервные копии и журналы остаются внутри Windows-проекта, но не дублируются в сборочном архиве. Архив с существующим именем не перезаписывается. Сохранить выведенный SHA256.

## Linux-ВМ, SSH

Выполнять последовательно. При любой ошибке остановиться. Если новый каталог уже существует, не распаковывать поверх него.

```bash
cd ~/goose-stand/development
sha256sum goose-device-0.3.2-color.2.zip
mkdir goose-device_0.3.2-color.2
python3 -m zipfile -e goose-device-0.3.2-color.2.zip goose-device_0.3.2-color.2
cd goose-device_0.3.2-color.2
python3 tools/verify_release.py
docker build -t goose-device:0.3.2-color.2 .
```

Сравнить SHA256 с Windows до распаковки. Проект лежит непосредственно в корне распакованного каталога, без дополнительной папки goose-device.

После успешной сборки:

```bash
docker run --rm --network none --entrypoint /opt/venv/bin/python goose-device:0.3.2-color.2 -m unittest discover -s /opt/goose-device/tests -p test_console_color.py -v
sh scripts/check-image.sh goose-device:0.3.2-color.2
```

Ожидается 19 цветовых тестов OK без пропусков и шесть CONFIG_OK. Dockerfile также запускает полный набор тестов.

## GNS3

Создать отдельный шаблон/узлы из goose-device:0.3.2-color.2. Существующие контейнеры не обновляются сборкой нового образа. Сохранять старые узлы и журналы.

В соответствующих консолях новых устройств:

```bash
ip link set dev eth0 up
GOOSE_LOG_COLOR=always runtime-kc-01
```

Для УСО использовать runtime-uso-01 или runtime-uso-02. Ожидаются целиком цветные строки, в том числе публикации и приёмы. Приложение остановить Ctrl+C перед следующим запуском.

Для режима без оформления:

```bash
GOOSE_LOG_COLOR=never runtime-kc-01
```

В режиме always конвейер tee сохраняет ANSI-коды stdout. Собственный файл приложения остаётся чистым. Проверять его отдельно.

## Откат

Резервный ZIP содержит исходные четыре файла и PATCH_BACKUP_INFO.json. Для отката остановить разработку, восстановить только исходные файлы по их относительным путям, не копируя PATCH_BACKUP_INFO.json в проект, и выполнить tools/verify_release.py. Эта доработка не добавляет файлов в манифест. Резервная копия возвращает именно color.1.

## Проверка комплекта

В среде ассистента восстановлены предоставленные пользователем исходники logger/header. Применён установщик на временном проекте, проверены check-only без изменений, SHA-256 манифеста и отказ от повторной установки. Компиляция с -std=c11 -Wall -Wextra -Werror; 19 новых тестов прошли без пропусков, включая PTY, TX/RX, весь текст строки, сброс, чистоту файла, экранирование и усечение длинного detail.

Полный проект пользователя, его старые драйверы тестов, Docker и GNS3 в среде ассистента не запускались.
