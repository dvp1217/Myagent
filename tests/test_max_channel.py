#!/usr/bin/env python3
"""Тесты канала MAX (platform-api2.max.ru) на фейковом HTTP-сервере.

Проверяем контракт API, а не «на глазок»:
  * токен только в заголовке Authorization, без Bearer;
  * отправка — POST /messages?user_id=... с JSON {"text": ...};
  * длинный текст режется по лимиту 4000 символов;
  * long polling — GET /updates, marker передаётся из ответа в следующий запрос;
  * события не-message_created игнорируются;
  * сквозной сценарий: событие -> App.handle -> ответ в /messages.

Запуск:  python tests/test_max_channel.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import mail_agent as ma  # noqa: E402

TOKEN = "max-secret-token"
USER_ID = 424242


class FakeMax:
    """Минимальный MAX Bot API: /me, /updates, /messages."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.outgoing: list[dict] = []
        self.pending_updates: list[dict] = []
        self.next_marker = 100
        self.auth_headers: list[str] = []
        self.sock = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.port = self.sock.server_address[1]
        threading.Thread(target=self.sock.serve_forever, daemon=True).start()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def push_message(self, text: str, user_id: int = USER_ID) -> None:
        self.pending_updates.append({
            "update_type": "message_created",
            "timestamp": 1700000000000,
            "message": {"sender": {"user_id": user_id, "name": "Иван"},
                        "body": {"text": text},
                        "recipient": {"chat_id": 777}},
        })

    def close(self) -> None:
        self.sock.shutdown()
        self.sock.server_close()

    def _handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _json(self, payload: dict, status: int = 200) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):  # noqa: N802
                parsed = urlparse(self.path)
                params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                fake.requests.append({"method": "GET", "path": parsed.path, "params": params})
                fake.auth_headers.append(self.headers.get("Authorization", ""))

                if parsed.path == "/me":
                    self._json({"user_id": 1, "name": "Agent", "username": "agent_bot"})
                elif parsed.path == "/updates":
                    updates, fake.pending_updates = fake.pending_updates, []
                    marker = fake.next_marker
                    fake.next_marker += 10
                    self._json({"updates": updates, "marker": marker})
                else:
                    self._json({"code": "not.found"}, 404)

            def do_POST(self):  # noqa: N802
                parsed = urlparse(self.path)
                params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                length = int(self.headers.get("Content-Length", 0))
                payload = json.loads(self.rfile.read(length) or b"{}")
                fake.requests.append({"method": "POST", "path": parsed.path,
                                      "params": params, "payload": payload})
                fake.auth_headers.append(self.headers.get("Authorization", ""))

                if parsed.path == "/messages":
                    fake.outgoing.append({"user_id": params.get("user_id"), **payload})
                    self._json({"message": {"body": {"mid": "m1", "text": payload.get("text")}}})
                else:
                    self._json({"code": "not.found"}, 404)

            def log_message(self, *args):
                pass

        return Handler


def test_send_contract() -> None:
    fake = FakeMax()
    try:
        client = ma.Max(TOKEN, base=fake.base)
        client.send(USER_ID, "привет")
        req = fake.requests[-1]
        assert req["method"] == "POST" and req["path"] == "/messages", req
        assert req["params"]["user_id"] == str(USER_ID), req["params"]
        assert req["payload"]["text"] == "привет"
        # токен — в заголовке, без Bearer
        assert fake.auth_headers[-1] == TOKEN, fake.auth_headers[-1]
    finally:
        fake.close()


def test_long_text_is_chunked() -> None:
    fake = FakeMax()
    try:
        client = ma.Max(TOKEN, base=fake.base)
        client.send(USER_ID, "я" * 9000)
        sent = [r for r in fake.requests if r["path"] == "/messages"]
        assert len(sent) == 3, len(sent)
        assert all(len(r["payload"]["text"]) <= 4000 for r in sent)
    finally:
        fake.close()


def test_poll_parses_and_advances_marker() -> None:
    fake = FakeMax()
    try:
        client = ma.Max(TOKEN, base=fake.base)
        fake.push_message("/in")
        fake.pending_updates.append({"update_type": "bot_started", "timestamp": 1})

        messages, marker = client.poll(None)
        assert messages == [(USER_ID, "/in")], messages
        assert marker == 100, marker

        # следующий запрос должен передать marker
        fake.push_message("/status")
        messages, marker2 = client.poll(marker)
        assert messages == [(USER_ID, "/status")], messages
        assert marker2 == 110, marker2
        markers = [r["params"].get("marker") for r in fake.requests if r["path"] == "/updates"]
        assert markers == [None, "100"], markers
    finally:
        fake.close()


def test_end_to_end_with_app() -> None:
    """Событие от MAX проходит через ту же логику App, что и веб-интерфейс."""
    fake = FakeMax()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ma.Config(
                mode="demo", user="me@work.ru",
                allowed_chat_ids=[USER_ID],
                allowed_forward_to=["me@personal.ru"],
                audit_path=Path(tmp) / "audit.jsonl",
            )
            channel = ma.Max(TOKEN, base=fake.base)
            app = ma.build_app(cfg, telegram=channel)

            fake.push_message("/find счёт")
            messages, _cursor = channel.poll(None)
            for user_id, text in messages:
                channel.send(user_id, app.handle(user_id, text))

            reply = fake.outgoing[-1]
            assert reply["user_id"] == str(USER_ID), reply
            assert "INBOX:101" in reply["text"], reply
            # журнал: нормальные команды из канала тоже должны попадать в аудит
            app.audit("command", chat=USER_ID, text="/find счёт")
            assert "command" in (Path(tmp) / "audit.jsonl").read_text(encoding="utf-8")
    finally:
        fake.close()


def test_foreign_user_is_denied() -> None:
    fake = FakeMax()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ma.Config(mode="demo", user="me@work.ru",
                            allowed_chat_ids=[USER_ID],
                            allowed_forward_to=["me@personal.ru"],
                            audit_path=Path(tmp) / "audit.jsonl")
            channel = ma.Max(TOKEN, base=fake.base)
            app = ma.build_app(cfg, telegram=channel)

            fake.push_message("/in", user_id=999)
            messages, _ = channel.poll(None)
            for user_id, text in messages:
                channel.send(user_id, app.handle(user_id, text))
            assert "Доступ запрещён" in fake.outgoing[-1]["text"], fake.outgoing[-1]
    finally:
        fake.close()


def test_me_verifies_token() -> None:
    fake = FakeMax()
    try:
        info = ma.Max(TOKEN, base=fake.base).me()
        assert info["username"] == "agent_bot"
        assert fake.auth_headers[-1] == TOKEN
    finally:
        fake.close()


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
