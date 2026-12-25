#!/usr/bin/env python3
"""desktop_app.py — точка входа настольного приложения «Почтовый агент».

Собирается в один .exe через PyInstaller (см. .github/workflows/build-exe.yml):
    pyinstaller --onefile --windowed --name MailAgent --paths scripts scripts/desktop_app.py

Режимы:
    MailAgent.exe                 — открыть окно приложения
    MailAgent.exe --check         — самопроверка без окна (конфиг, логика, tkinter)
    MailAgent.exe --demo          — принудительно демо-режим, без реальной почты
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mail_agent as ma  # noqa: E402

APP_TITLE = "Почтовый агент"


def check(require_gui: bool = False) -> int:
    """Самопроверка для CI: конфиг, хранилище, разбор писем, наличие tkinter."""
    # На Windows консоль по умолчанию не UTF-8: без этого кириллица в print
    # роняет процесс с UnicodeEncodeError.
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    ok = True
    print("== самопроверка почтового агента ==")
    try:
        cfg = ma.Config(mode="demo", user="check@local", allowed_chat_ids=[1],
                        allowed_forward_to=["me@local"])
        print("конфиг: ok")
    except Exception as exc:  # noqa: BLE001
        print("конфиг: ОШИБКА", exc)
        return 1
    try:
        app = ma.build_app(cfg, telegram=ma.FakeTelegram())
        messages = app.store.recent("INBOX", 5)
        assert messages, "демо-ящик пуст"
        reply = app.handle(0, "/find счёт")
        assert "INBOX:101" in reply, reply
        print(f"логика: ok (писем в демо-ящике: {len(messages)})")
    except Exception as exc:  # noqa: BLE001
        print("логика: ОШИБКА", exc)
        ok = False
    try:
        with __import__("tempfile").TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.json"
            cfg.save(path)
            assert ma.Config.load(path).user == cfg.user
        print("файл настроек: ok")
    except Exception as exc:  # noqa: BLE001
        print("файл настроек: ОШИБКА", exc)
        ok = False
    try:
        import tkinter  # noqa: F401
        print("tkinter: ok")
    except Exception as exc:  # noqa: BLE001
        print(f"tkinter: недоступен ({exc})")
        if require_gui:
            ok = False
    print("итог:", "всё в порядке" if ok else "есть проблемы")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    parser = argparse.ArgumentParser(description="Настольное приложение почтового агента")
    parser.add_argument("--check", action="store_true", help="самопроверка без окна")
    parser.add_argument("--require-gui", action="store_true", help="считать отсутствие tkinter ошибкой")
    parser.add_argument("--demo", action="store_true", help="принудительно демо-режим")
    args = parser.parse_args(argv)

    if args.check:
        return check(args.require_gui)

    # tkinter подключается только здесь: самопроверка и серверная часть
    # должны работать и на машинах без графической библиотеки.
    from gui_app import run_gui
    return run_gui(demo=args.demo)


if __name__ == "__main__":
    raise SystemExit(main())
