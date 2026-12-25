#!/usr/bin/env python3
"""Тесты mail_agent.py: демо-ящик, фейковый Telegram/SMTP, локальный просмотрщик.

Запуск:  python tests/test_mail_agent.py     (pytest тоже подхватит)
"""

from __future__ import annotations

import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import mail_agent as ma  # noqa: E402

CHAT = 777


def make_app(tmp: Path, chat_ids=(CHAT,), forward_to=("me@personal.ru",)) -> ma.App:
    cfg = ma.Config(
        mode="demo",
        user="me@work.ru",
        allowed_chat_ids=list(chat_ids),
        allowed_forward_to=list(forward_to),
        audit_path=tmp / "audit.jsonl",
        ttl=600,
        serve_host="127.0.0.1",
        serve_port=0,
    )
    return ma.build_app(cfg, telegram=ma.FakeTelegram())


def test_list_and_search() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(Path(tmp))

        inbox = app.handle(CHAT, "/in")
        assert "Счёт №4821" in inbox and "INBOX:101" in inbox, inbox

        outbox = app.handle(CHAT, "/out")
        assert "Согласование договора" in outbox and "Sent:202" in outbox, outbox

        found = app.handle(CHAT, "/find ромашка")
        assert "INBOX:101" in found and "Sent:201" in found, found

        missing = app.handle(CHAT, "/find абракадабра")
        assert "Ничего не найдено" in missing

        shown = app.handle(CHAT, "/show INBOX:102")
        assert "правки" in shown.lower() and "ivanov@postavshik.ru" in shown, shown


def test_authorization() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(Path(tmp), chat_ids=(CHAT,))
        assert app.handle(999999, "/in") == "Доступ запрещён."
        # чужой чат не должен оставить даже намёка на содержимое
        assert "Счёт" not in app.handle(999999, "/find счёт")
        audit = (Path(tmp) / "audit.jsonl").read_text(encoding="utf-8")
        assert '"denied"' in audit


def test_forward_two_step() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(Path(tmp))
        reply = app.handle(CHAT, "/send INBOX:101")
        assert "/confirm" in reply, reply
        code = reply.rsplit("/confirm", 1)[1].strip()

        # до подтверждения ничего не отправлено
        assert app.mailer.sent == []

        done = app.handle(CHAT, f"/confirm {code}")
        assert "Переслано" in done, done
        assert len(app.mailer.sent) == 1

        mail = app.mailer.sent[0]
        assert mail["To"] == "me@personal.ru"
        assert mail["Subject"].startswith("Fwd: Счёт №4821")
        assert "12 500" in mail.get_content()

        # код одноразовый
        assert "не найден" in app.handle(CHAT, f"/confirm {code}")

        audit = (Path(tmp) / "audit.jsonl").read_text(encoding="utf-8")
        assert '"sent"' in audit and '"send_requested"' in audit


def test_forward_refuses_foreign_address() -> None:
    """Даже если бы кто-то подменил адрес — белый список не пускает."""
    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(Path(tmp), forward_to=("me@personal.ru",))
        app.handle(CHAT, "/send INBOX:101")
        code = next(iter(app.pending))
        app.pending[code]["to"] = "attacker@evil.tld"
        refused = app.handle(CHAT, f"/confirm {code}")
        assert "белом списке" in refused, refused
        assert app.mailer.sent == []


def test_no_forward_config_blocks_everything() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(Path(tmp), forward_to=())
        reply = app.handle(CHAT, "/send INBOX:101")
        assert "запрещена" in reply, reply
        assert app.pending == {}


def test_code_expires() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(Path(tmp))
        app.cfg.ttl = 0.05
        app.handle(CHAT, "/send INBOX:101")
        code = next(iter(app.pending))
        time.sleep(0.1)
        assert "истёк" in app.handle(CHAT, f"/confirm {code}")
        assert app.mailer.sent == []


def test_status_and_log() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(Path(tmp))
        app.handle(CHAT, "/send INBOX:101")
        status = app.handle(CHAT, "/status")
        assert "демо" in status and "me@work.ru" in status, status
        log = app.handle(CHAT, "/log")
        assert "send_requested" in log, log


def test_unknown_command() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(Path(tmp))
        reply = app.handle(CHAT, "/delete INBOX:101")
        assert "Не понимаю" in reply


def test_viewer_http() -> None:
    """Просмотрщик реально отдаёт HTML со списком и работает поиск."""
    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(Path(tmp))
        server = ma.ThreadingHTTPServer(("127.0.0.1", 0), ma.make_handler(app))
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{port}"
            with urllib.request.urlopen(f"{base}/", timeout=10) as resp:
                page = resp.read().decode("utf-8")
            assert resp.status == 200
            assert "Счёт №4821" in page and "INBOX:101" in page, page[:400]

            with urllib.request.urlopen(f"{base}/?folder=Sent", timeout=10) as resp:
                sent = resp.read().decode("utf-8")
            assert "Согласование договора" in sent

            with urllib.request.urlopen(f"{base}/?q={urllib.parse.quote('договор')}", timeout=10) as resp:
                found = resp.read().decode("utf-8")
            assert "Договор поставки" in found and "Счёт №4821" not in found

            # неизвестная папка не должна ломать сервер
            with urllib.request.urlopen(f"{base}/?folder=../../etc", timeout=10) as resp:
                assert resp.status == 200
        finally:
            server.shutdown()
            server.server_close()


def test_forward_keeps_attachments() -> None:
    """Счёт без PDF бесполезен: вложения должны уезжать вместе с письмом."""
    from email.message import EmailMessage as StdMessage

    src = StdMessage()
    src["Subject"] = "Счёт №4821"
    src["From"] = "buh@romashka.ru"
    src["To"] = "me@work.ru"
    src["Date"] = "Thu, 25 Dec 2026 10:00:00 +0300"
    src.set_content("Во вложении счёт.")
    src.add_attachment(b"%PDF-1.4 fake invoice", maintype="application",
                       subtype="pdf", filename="schet_4821.pdf")

    original = ma.parse_message(src.as_bytes(), "INBOX", "301")
    mail = ma.build_forward(original, "me@personal.ru", "me@work.ru")

    assert mail.is_multipart()
    names = [part.get_filename() for part in mail.walk() if part.get_filename()]
    assert "schet_4821.pdf" in names, names
    payloads = [part.get_payload(decode=True) for part in mail.walk()
                if part.get_filename() == "schet_4821.pdf"]
    assert payloads and payloads[0].startswith(b"%PDF-1.4")


def test_forward_builder_preserves_content() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(Path(tmp))
        original = app.store.fetch("INBOX", "102")
        mail = ma.build_forward(original, "me@personal.ru", "me@work.ru")
        body = mail.get_content()
        assert "ivanov@postavshik.ru" in body
        assert "правками" in body.lower()
        assert mail["To"] == "me@personal.ru"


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
