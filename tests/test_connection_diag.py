#!/usr/bin/env python3
"""Тесты диагностики подключения: нормализация имени, разбор ошибок входа.

Проверяем ровно те случаи, из-за которых в приложении появлялось
«[Errno 11001] getaddrinfo failed» без пояснений.
"""

from __future__ import annotations

import imaplib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import mail_agent as ma  # noqa: E402


class FakeClient:
    """Подмена imaplib.IMAP4_SSL: разные сценарии ответа сервера."""

    mode = "ok"
    seen_login: tuple[str, str] | None = None
    caps = "IMAP4rev1 AUTH=PLAIN"

    def __init__(self, host, port, timeout=None, ssl_context=None):
        self.capabilities = (self.caps,)

    def login(self, user, password):
        FakeClient.seen_login = (user, password)
        if FakeClient.mode == "ok":
            return ("OK", [b"logged in"])
        if FakeClient.mode == "bad":
            raise imaplib.IMAP4.error("[AUTHENTICATIONFAILED] Invalid credentials")
        if FakeClient.mode == "ntlm":
            raise imaplib.IMAP4.error("[PRIVACYREQUIRED] LOGIN disabled")
        raise imaplib.IMAP4.error("что-то ещё")

    def list(self):
        return "OK", [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\HasNoChildren) "/" "\xd0\x9e\xd1\x82\xd0\xbf\xd1\x80\xd0\xb0\xd0\xb2\xd0\xbb\xd0\xb5\xd0\xbd\xd0\xbd\xd1\x8b\xd0\xb5"',
        ]

    def logout(self):
        return ("BYE", [])


def with_fake_client(func):
    original = ma.imaplib.IMAP4_SSL
    ma.imaplib.IMAP4_SSL = FakeClient
    try:
        func()
    finally:
        ma.imaplib.IMAP4_SSL = original


def test_normalize_host() -> None:
    cases = {
        "  https://mail1.eprog.tatenergo.ru/  ": "mail1.eprog.tatenergo.ru",
        "mail1.eprog.tatenergo.ru.": "mail1.eprog.tatenergo.ru",
        "mail1.eprog.tatenergo.ru:993": "mail1.eprog.tatenergo.ru",
        "MAIL1.Eprog.Tatenergo.RU": "mail1.eprog.tatenergo.ru",
        "imap:// mail.example.ru": "mail.example.ru",
        "": "",
    }
    for raw, expected in cases.items():
        assert ma.normalize_host(raw) == expected, (raw, ma.normalize_host(raw))


def test_dns_error_text() -> None:
    assert "Не указан сервер" in ma.describe_dns_error("")
    assert "пробел" in ma.describe_dns_error("mail .ru")
    assert "схема" in ma.describe_dns_error("https://mail.ru")
    assert "не разрешается" in ma.describe_dns_error("mail1.example.ru")


def test_diagnose_reports_dns_failure() -> None:
    cfg = ma.Config(mode="imap", imap_host="no-such-host.invalid", user="u@x.ru", password="p")
    report = ma.diagnose_connection(cfg)
    assert "1) DNS: ОШИБКА" in report, report
    assert "не разрешается" in report
    assert "ИТОГ" in report


def test_diagnose_requires_credentials() -> None:
    cfg = ma.Config(mode="imap", imap_host="localhost", user="", password="")
    report = ma.diagnose_connection(cfg)
    # localhost разрешается, но порт закрыт -> отчёт всё равно понятный
    assert "ИТОГ" in report


def test_login_success_lists_folders() -> None:
    def scenario():
        FakeClient.mode = "ok"
        ok, message, folders = ma._probe_imap_login("mail.example.ru", 993, "user@example.ru", "pass")
        assert ok is True, message
        assert "INBOX" in folders, folders
        assert "Отправленные" in folders, folders
        assert ma.pick_folder(folders, "Sent") == "Отправленные"
        assert FakeClient.seen_login == ("user@example.ru", "pass")

    with_fake_client(scenario)


def test_login_bad_password_message() -> None:
    def scenario():
        FakeClient.mode = "bad"
        ok, message, folders = ma._probe_imap_login("mail.example.ru", 993, "user", "bad")
        assert ok is False
        assert "формат логина" in message, message
        assert folders == []

    with_fake_client(scenario)


def test_login_requires_ntlm_message() -> None:
    def scenario():
        FakeClient.mode = "ntlm"
        FakeClient.caps = "IMAP4rev1 AUTH=NTLM"
        ok, message, _folders = ma._probe_imap_login("mail.example.ru", 993, "user", "pass")
        assert ok is False
        assert "NTLM" in message or "OAuth" in message, message

    with_fake_client(scenario)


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
