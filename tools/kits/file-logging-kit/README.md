# Установка файлового журналирования в текущий проект

Комплект меняет ваш проект на месте с проверкой исходного манифеста и резервной копией. Не копировать payload вручную. Версия становится 0.3.2, папка goose-device_0.3.1 остаётся на месте. Старые Docker-образы не удаляются.

## Windows PowerShell

Распаковать ZIP в development, чтобы появилась папка file-logging-kit рядом с goose-device_0.3.1. Закрыть редакторы исходников/не менять файлы во время установки.

```powershell
Set-Location -LiteralPath 'E:\Yandex.Disk\Транснефть Работа\TN work\Испытательный стенд\GNS3-Lab\development'
.\goose-device_0.3.0\.venv\Scripts\python.exe .\file-logging-kit\install_file_logging.py --project .\goose-device_0.3.1
```

Это только проверка, файлы не меняются. Затем:

```powershell
.\goose-device_0.3.0\.venv\Scripts\python.exe .\file-logging-kit\install_file_logging.py --project .\goose-device_0.3.1 --apply
.\goose-device_0.3.0\.venv\Scripts\python.exe .\goose-device_0.3.1\tools\verify_release.py
.\goose-device_0.3.0\.venv\Scripts\python.exe -m unittest discover -s .\goose-device_0.3.1\tests -v
```

При любой ошибке остановиться, не обходить манифест. Резервный ZIP: goose-device_0.3.1/artifacts/backups/. Полный новый архив: development/goose-device-unified-0.3.2.zip. При существующем таком архиве установщик откажет; не удалять неизвестную предыдущую сборку, сначала сохранить/разобраться.

## Перенос и сборка

```powershell
scp .\goose-device-unified-0.3.2.zip gns3@192.168.56.104:~/goose-stand/development/
```

Linux-ВМ:

```bash
cd ~/goose-stand/development
mkdir goose-device_0.3.2
python3 -m zipfile -e goose-device-unified-0.3.2.zip goose-device_0.3.2
cd goose-device_0.3.2/goose-device
docker build -t goose-device:0.3.2 .
sh scripts/check-image.sh goose-device:0.3.2
```

При ошибке mkdir не распаковывать поверх имеющегося каталога. Новый GNS3 template goose-device-0.3.2 (имя БЕЗ двоеточия), image=goose-device:0.3.2 (двоеточие ОСТАЁТСЯ), /bin/bash, Telnet, один eth0. Команды runtime прежние. LOG_OPENED покажет реальный путь внутри контейнера.

Полная инструкция и ограничения после установки: docs/05_file_logging.md. Данные событий пишутся в stdout И файл. Файлы не оказываются на E: сами собой — для этого tools/collect_logs.py. PCAP отдельно через Wireshark. Сетевые характеристики/сценарии не изменяются; файловый I/O добавляет ещё не измеренные накладные расходы.
