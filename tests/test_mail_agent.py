#!/usr/bin/env python3
"""Тесты mail_agent.py: демо-ящик, фейковый Telegram/SMTP, локальный просмотрщик.

Запуск:  python tests/test_mail_agent.py     (pytest тоже подхватит)
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import urllib.error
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


TOKEN = "test-token-123"


def _serve(app, token: str = TOKEN):
    server = ma.ThreadingHTTPServer(("127.0.0.1", 0), ma.make_handler(app, token))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def _get(url: str, token: str | None = None):
    req = urllib.request.Request(url)
    if token:
        req.add_header("X-Auth-Token", token)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8"), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8"), dict(exc.headers)


def _post(url: str, payload: dict, token: str | None = None):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    if token:
        req.add_header("X-Auth-Token", token)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def test_web_requires_token() -> None:
    """Свой интерфейс вместо мессенджера: без токена наружу ничего не отдаётся."""
    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(Path(tmp))
        server, base = _serve(app)
        try:
            status, page, _ = _get(f"{base}/")
            assert status == 401 and "Токен доступа" in page, (status, page[:200])

            status, _, _ = _get(f"{base}/view")
            assert status == 401

            status, data = _post(f"{base}/api/command", {"text": "/in"})
            assert status == 401 and "токен" in data["reply"].lower(), data

            status, data = _post(f"{base}/api/command", {"text": "/in"}, token="wrong")
            assert status == 401, data

            # правильноый токен в query -> страница + cookie
            status, page, headers = _get(f"{base}/?t={TOKEN}")
            assert status == 200 and "Почтовый агент" in page, page[:200]
            assert "mma_token" in headers.get("Set-Cookie", ""), headers

            # healthz и манифест доступны без токена (PWA)
            assert _get(f"{base}/healthz")[0] == 200
            status, manifest, _ = _get(f"{base}/manifest.webmanifest")
            assert status == 200 and "Почтовый агент" in manifest
            assert _get(f"{base}/sw.js")[0] == 200

            audit = (Path(tmp) / "audit.jsonl").read_text(encoding="utf-8")
            assert "web_denied" in audit
        finally:
            server.shutdown()
            server.server_close()


def test_web_command_flow() -> None:
    """Полный сценарий с телефона: /find -> /send -> /confirm через HTTP."""
    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(Path(tmp))
        server, base = _serve(app)
        try:
            status, data = _post(f"{base}/api/command", {"text": "/find счёт"}, token=TOKEN)
            assert status == 200 and "INBOX:101" in data["reply"], data

            status, data = _post(f"{base}/api/command", {"text": "/send INBOX:101"}, token=TOKEN)
            assert status == 200 and "/confirm" in data["reply"], data
            code = data["reply"].rsplit("/confirm", 1)[1].strip()

            status, data = _post(f"{base}/api/command",
                                 {"text": f"/confirm {code}"}, token=TOKEN)
            assert status == 200 and "Переслано" in data["reply"], data
            assert len(app.mailer.sent) == 1
        finally:
            server.shutdown()
            server.server_close()


def test_viewer_http() -> None:
    """Просмотрщик отдаёт HTML со списком и ищет (после авторизации)."""
    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(Path(tmp))
        server, base = _serve(app)
        try:
            status, page, _ = _get(f"{base}/view", token=TOKEN)
            assert status == 200
            assert "Счёт №4821" in page and "INBOX:101" in page, page[:400]

            status, sent, _ = _get(f"{base}/view?folder=Sent", token=TOKEN)
            assert "Согласование договора" in sent

            status, found, _ = _get(f"{base}/view?q={urllib.parse.quote('договор')}", token=TOKEN)
            assert "Договор поставки" in found and "Счёт №4821" not in found

            status, _, _ = _get(f"{base}/view?folder=../../etc", token=TOKEN)
            assert status == 200      # неизвестная папка не ломает сервер

            status, _, _ = _get(f"{base}/nope", token=TOKEN)
            assert status == 404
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


def test_pick_folder_russian_and_english() -> None:
    """Папка «Отправленные» называется по-разному — должны находить её сами."""
    names = ["INBOX", "Отправленные", "Удалённые", "Черновики"]
    assert ma.pick_folder(names, "Sent") == "Отправленные"

    english = ["INBOX", "Sent Items", "Drafts"]
    assert ma.pick_folder(english, "Отправленные") == "Sent Items"

    gmail = ["INBOX", "[Gmail]/Sent Mail"]
    assert ma.pick_folder(gmail, "Sent") == "[Gmail]/Sent Mail"

    exact = ["INBOX", "Sent"]
    assert ma.pick_folder(exact, "Sent") == "Sent"

    # регистр не важен
    assert ma.pick_folder(["inbox", "sent items"], "Sent Items") == "sent items"

    # ничего не подошло и список пуст — оставляем как задано
    assert ma.pick_folder(["INBOX"], "Sent") == "Sent"
    assert ma.pick_folder([], "Sent") == "Sent"
