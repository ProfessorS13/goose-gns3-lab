# Замена существующего проекта целиком

Не копировать новые файлы поверх старого каталога. Не удалять рабочую версию и старые образы. Остановить приложения/GNS3-проекты. Переименовать текущий каталог и распаковать чистый проект. Проверить сначала без активного обмена, затем в отдельном GNS3-проекте. Откат — использовать старый каталог и старый шаблон/образ.

## 1. Windows

Поместить goose-device-unified-0.3.0.zip в каталог development (не внутрь старого goose-device).

```powershell
Set-Location -LiteralPath 'E:\Yandex.Disk\Транснефть Работа\TN work\Испытательный стенд\GNS3-Lab\development'
Rename-Item -LiteralPath .\goose-device -NewName ('goose-device-before-unified-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
Expand-Archive -LiteralPath .\goose-device-unified-0.3.0.zip -DestinationPath .
Set-Location .\goose-device
```

ZIP содержит верхний каталог goose-device. Если новое имя уже существует или команда вернула ошибку, остановиться. Не использовать -Force для распаковки поверх существующего проекта. Старые baselines не перемещать/не редактировать.

Создать новое venv и выполнить команды README. Старое .venv в новую версию не переносить. Убедиться в 3 PUB/5 SUB для base, 4 PUB/7 SUB для multipub через конфиги и проверки.

## 2. Передать сам ZIP на ВМ, не Windows .venv

PowerShell из development:

```powershell
scp .\goose-device-unified-0.3.0.zip gns3@192.168.56.104:~/goose-stand/development/
```

## 3. Linux-ВМ (SSH)

```bash
cd ~/goose-stand/development
mv -- goose-device "goose-device-before-unified-$(date +%Y%m%d-%H%M%S)"
python3 -m zipfile -e goose-device-unified-0.3.0.zip .
cd goose-device
docker build -t goose-device:0.3.0 .
sh scripts/check-image.sh goose-device:0.3.0
```

Не переносить старые generated/configs поверх новых. Нельзя считать сборку законченной до успешного конца Docker и check-image. При сетевой ошибке apt/git/pip сохранить точный вывод: это не обязательно ошибка прикладного C-кода. При ошибке сборки/приёма сохранить новую папку для диагностики; старую рабочую папку не удалять.

## 4. GNS3

Создать НОВЫЙ шаблон с образом goose-device:0.3.0 и НОВЫЕ узлы. Изменение шаблона не является миграцией старых контейнеров. Никаких старых publisher одновременно в одном L2-сегменте. Проверить базовый профиль, затем multipub. После успеха использовать новую папку как единственный рабочий проект, старую оставить резервной копией до завершения регрессии.
