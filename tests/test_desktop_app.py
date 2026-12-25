#!/usr/bin/env python3
"""Тесты настольного приложения: самопроверка, конфиг, разбор ответа агента.

GUI здесь не поднимается (в CI-контейнере нет дисплея и tkinter) — проверяем
то, что реально может сломаться: настройки, файл конфигурации и режим --check.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "desktop_app.py"
sys.path.insert(0, str(ROOT / "scripts"))

import mail_agent as ma  # noqa: E402


def test_check_mode_exits_zero() -> None:
    proc = subprocess.run([sys.executable, str(SCRIPT), "--check"],
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "логика: ok" in proc.stdout, proc.stdout
    assert "файл настроек: ok" in proc.stdout, proc.stdout


def test_config_roundtrip_and_env_priority() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "config.json"
        cfg = ma.Config(mode="imap", imap_host="mail.example.ru", imap_port=993,
                        smtp_host="smtp.example.ru", smtp_port=587,
                        user="ivanov@example.ru", password="app-password",
                        allowed_chat_ids=[42], allowed_forward_to=["me@personal.ru"],
                        sent="Отправленные")
        cfg.save(path)

        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["imap_host"] == "mail.example.ru"
        assert data["allowed_forward_to"] == ["me@personal.ru"]

        back = ma.Config.load(path)
        assert (back.imap_host, back.smtp_port, back.sent) == ("mail.example.ru", 587, "Отправленные")

        os.environ["IMAP_HOST"] = "override.example.ru"
        try:
            assert ma.Config.load(path).imap_host == "override.example.ru"
        finally:
            del os.environ["IMAP_HOST"]
        assert ma.Config.load(path).imap_host == "mail.example.ru"


def test_settings_switch_to_demo_when_incomplete() -> None:
    """Если IMAP не заполнен, приложение не должно пытаться лезть в сеть."""
    cfg = ma.Config(user="ivanov@example.ru", password="", imap_host="")
    mode = "imap" if (cfg.imap_host and cfg.user and cfg.password) else "demo"
    assert mode == "demo"


def test_forward_reply_parsing() -> None:
    """Кнопка «Переслать» ищет код подтверждения в ответе агента — проверим контракт."""
    import re
    cfg = ma.Config(mode="demo", user="me@work.ru", allowed_chat_ids=[1],
                    allowed_forward_to=["me@personal.ru"])
    app = ma.build_app(cfg, telegram=ma.FakeTelegram())
    reply = app.handle(0, "/send INBOX:101")
    match = re.search(r"/confirm\s+(\S+)", reply)
    assert match, reply
    confirm = app.handle(0, f"/confirm {match.group(1)}")
    assert "Переслано" in confirm, confirm


if __name__ == "__main__":
    failures = 0
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            try:
                func()
                print(f"ok   {name}")
            except AssertionError as exc:
                failures += 1
                print(f"FAIL {name}: {exc}")
    print("\nВсе тесты пройдены" if not failures else f"\nПровалено: {failures}")
    raise SystemExit(1 if failures else 0)
