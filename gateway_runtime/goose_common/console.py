"""
Консоль Windows в UTF-8: и вывод на экран, и перенаправление в файл или канал.

Без этого Python на русской Windows пишет в stdout/stderr кодировкой cp1251,
а консоль и PowerShell читают её как cp866 — в логе вместо «Сертификат»
появляется «╤хЁЄшЇшърЄ». Функция идемпотентна и безопасна на других ОС.
"""
from __future__ import annotations

import sys


def setup_console() -> None:
    """Переключить консоль и стандартные потоки на UTF-8."""
    if sys.platform == "win32":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            kernel32.SetConsoleOutputCP(65001)      # кодовая страница консоли
            kernel32.SetConsoleCP(65001)
        except Exception:                            # нет консоли (GUI, служба)
            pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            # поток подменён (pytest, GUI) или уже закрыт — не наша забота
            pass
