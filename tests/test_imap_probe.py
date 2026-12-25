#!/usr/bin/env python3
"""Тесты imap_probe.py на фейковом IMAP-сервере (без интернета и без реальной почты).

Запуск:  python tests/test_imap_probe.py
"""

from __future__ import annotations

import socket
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import imap_probe as ip  # noqa: E402

GREETING_OK = b"* OK [CAPABILITY IMAP4rev1 AUTH=PLAIN] fake ready\r\n"
GREETING_OAUTH = b"* OK [CAPABILITY IMAP4rev1 LOGINDISABLED AUTH=XOAUTH2] fake ready\r\n"
LIST_OK = (b'* LIST (\\HasNoChildren) "/" "INBOX"\r\n'
           b'* LIST (\\HasNoChildren) "/" "Sent"\r\n'
           b'* LIST (\\HasNoChildren) "/" "Trash"\r\n')


class FakeImap:
    """Минимальный IMAP: приветствие, CAPABILITY, LOGIN, LIST, SELECT, LOGOUT."""

    def __init__(self, mode: str):
        self.mode = mode
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        # первое соединение делает tcp-проверка порта и сразу закрывает его,
        # поэтому принимаем соединения в цикле, каждое — в своём потоке
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn) -> None:
        with conn:
            conn.sendall(GREETING_OAUTH if self.mode == "oauth" else GREETING_OK)
            buffer = b""
            while True:
                try:
                    chunk = conn.recv(4096)
                except OSError:
                    return
                if not chunk:
                    return
                buffer += chunk
                while b"\r\n" in buffer:
                    line, buffer = buffer.split(b"\r\n", 1)
                    tag, _, command = line.partition(b" ")
                    upper = command.upper()
                    if upper.startswith(b"CAPABILITY"):
                        caps = (b"IMAP4rev1 LOGINDISABLED AUTH=XOAUTH2" if self.mode == "oauth"
                                else b"IMAP4rev1 AUTH=PLAIN")
                        conn.sendall(b"* CAPABILITY " + caps + b"\r\n" +
                                     tag + b" OK capability done\r\n")
                    elif upper.startswith(b"LOGIN"):
                        if self.mode == "ok":
                            conn.sendall(tag + b" OK [CAPABILITY IMAP4rev1] logged in\r\n")
                        elif self.mode == "oauth":
                            conn.sendall(tag + b" NO [PRIVACYREQUIRED] password login disabled\r\n")
                        else:
                            conn.sendall(tag + b" NO [AUTHENTICATIONFAILED] invalid credentials\r\n")
                    elif upper.startswith(b"LIST"):
                        conn.sendall(LIST_OK + tag + b" OK list done\r\n")
                    elif upper.startswith(b"SELECT") or upper.startswith(b"EXAMINE"):
                        conn.sendall(b"* 42 EXISTS\r\n* OK [UIDVALIDITY 1] ok\r\n" +
                                     tag + b" OK [READ-ONLY] done\r\n")
                    elif upper.startswith(b"LOGOUT"):
                        conn.sendall(b"* BYE bye\r\n" + tag + b" OK done\r\n")
                        return
                    else:
                        conn.sendall(tag + b" OK done\r\n")

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def test_candidates_for_known_domains() -> None:
    plan = ip.candidates("ivan@company.ru", None)
    hosts = [(h, p) for h, p, _ in plan]
    assert ("imap.company.ru", 993) in hosts and ("mail.company.ru", 993) in hosts

    yandex = ip.candidates("ivan@yandex.ru", None)
    assert yandex[0][0] == "imap.yandex.ru"

    manual = ip.candidates("ivan@company.ru", "mx.company.ru")
    assert manual[0][0] == "mx.company.ru"

    # без дубликатов
    assert len(hosts) == len(set(hosts))


def test_credentials_not_sent_without_password() -> None:
    server = FakeImap("ok")
    try:
        res = ip.probe("127.0.0.1", server.port, "ivan@company.ru", "",
                       use_tls=False, timeout=5)
        assert res.reachable is True
        assert res.login_ok is None
        assert "не передавались" in res.verdict, res.verdict
    finally:
        server.close()


def test_successful_login_and_folders() -> None:
    server = FakeImap("ok")
    try:
        res = ip.probe("127.0.0.1", server.port, "ivan@company.ru", "secret",
                       use_tls=False, timeout=5)
        assert res.login_ok is True, res.error
        assert "IMAP работает" in res.verdict, res.verdict
        assert "INBOX" in res.folders and "Sent" in res.folders, res.folders
        assert res.inbox_total == 42, res.inbox_total
    finally:
        server.close()


def test_oauth_only_server() -> None:
    """Корпоративный сервер без basic auth: совет должен быть про OAuth, а не про пароль."""
    server = FakeImap("oauth")
    try:
        res = ip.probe("127.0.0.1", server.port, "ivan@company.ru", "secret",
                       use_tls=False, timeout=5)
        assert res.login_ok is False
        assert "OAuth" in res.verdict, res.verdict
        assert "LOGINDISABLED" in res.capabilities, res.capabilities
    finally:
        server.close()


def test_wrong_password() -> None:
    server = FakeImap("bad")
    try:
        res = ip.probe("127.0.0.1", server.port, "ivan@company.ru", "wrong",
                       use_tls=False, timeout=5)
        assert res.login_ok is False
        assert "пароль приложения" in res.verdict, res.verdict
    finally:
        server.close()


def test_closed_port() -> None:
    # порт, который точно никто не слушает
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    res = ip.probe("127.0.0.1", port, "ivan@company.ru", "secret", use_tls=False, timeout=2)
    assert res.reachable is False
    assert "порт закрыт" in res.verdict


def test_report_output(capsys=None) -> None:
    """Итоговый отчёт печатает готовые IMAP_HOST/IMAP_PORT."""
    import io
    import contextlib

    server = FakeImap("ok")
    try:
        results = [ip.probe("127.0.0.1", server.port, "ivan@company.ru", "secret",
                            use_tls=False, timeout=5)]
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            ip.print_report("ivan@company.ru", ["mx.company.ru"], results)
        text = buffer.getvalue()
        assert f"IMAP_HOST=127.0.0.1" in text and f"IMAP_PORT={server.port}" in text, text
    finally:
        server.close()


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
