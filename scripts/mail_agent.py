#!/usr/bin/env python3
"""mail_agent.py — просмотр рабочей почты и пересылка писем по команде с телефона.

Что умеет:
  * читает почту по IMAP (входящие и исходящие), ищет по теме/отправителю/тексту;
  * отдаёт список писем в Telegram-бота -> «просмотрщик входящих и исходящих с телефона»;
  * по команде пересылает выбранное письмо на личный адрес через SMTP;
  * локальный веб-просмотрщик на компьютере (`--serve`).

Почему Telegram, а не «свой API»: телефон уже в нём, не нужен ни VPN, ни
открытый порт, ни домен. Бот работает long-polling'ом — исходящих
соединений из вашей сети нет.

Жёсткие ограничения (осознанные, не отключайте):
  1. ALLOWED_CHAT_IDS — единственные чаты, которым бот вообще отвечает;
  2. ALLOWED_FORWARD_TO — единственные адреса, куда разрешено пересылать
     (ваша личная почта). Никаких «перешли на этот адрес»;
  3. пересылка только после двух шагов: /send -> код -> /confirm <код>;
  4. код живёт PENDING_TTL секунд и одноразовый;
  5. каждое действие пишется в audit.jsonl;
  6. IMAP открывается readonly — агент физически не может удалить письмо
     или пометить прочитанным.

Быстрый старт:
  set MAIL_MODE=demo
  python scripts/mail_agent.py --scan          # посмотреть демо-письма в консоли
  python scripts/mail_agent.py --serve         # http://127.0.0.1:8765

  Дальше поставить реальные IMAP/SMTP-параметры (см. docs/email-agent.md)
  и запустить: python scripts/mail_agent.py --bot
"""

from __future__ import annotations

import argparse
import datetime as dt
import email
import email.policy
import html
import imaplib
import json
import os
import re
import secrets
import smtplib
import ssl
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formatdate, parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MAX_TG = 3800            # безопасная длина одного сообщения в Telegram
BODY_PREVIEW = 1200      # сколько символов тела показывать в чате
RECENT_SCAN = 200        # сколько последних писем папки читать при поиске
DEFAULT_TTL = 600        # сколько живёт код подтверждения, секунд
MAX_ATTACH_TOTAL = 20 * 1024 * 1024   # лимит вложений при пересылке, байт


# ---------------------------------------------------------------------------
# Конфигурация
# ---------------------------------------------------------------------------
@dataclass
class Config:
    mode: str = "demo"                       # demo | imap
    imap_host: str = ""
    imap_port: int = 993
    smtp_host: str = ""
    smtp_port: int = 465
    user: str = ""
    password: str = ""
    telegram_token: str = ""
    allowed_chat_ids: list[int] = field(default_factory=list)
    allowed_forward_to: list[str] = field(default_factory=list)
    inbox: str = "INBOX"
    sent: str = "Sent"
    audit_path: Path = Path("logs/mail_agent_audit.jsonl")
    ttl: int = DEFAULT_TTL
    serve_host: str = "127.0.0.1"
    serve_port: int = 8765

    @staticmethod
    def from_env() -> "Config":
        def env(name: str, default: str = "") -> str:
            return os.environ.get(name, default).strip()

        def env_int(name: str, default: int) -> int:
            try:
                return int(env(name) or default)
            except ValueError:
                return default

        chats = [c for c in re.split(r"[,\s]+", env("ALLOWED_CHAT_IDS")) if c]
        return Config(
            mode=env("MAIL_MODE", "demo").lower(),
            imap_host=env("IMAP_HOST"),
            imap_port=env_int("IMAP_PORT", 993),
            smtp_host=env("SMTP_HOST"),
            smtp_port=env_int("SMTP_PORT", 465),
            user=env("MAIL_USER"),
            password=env("MAIL_PASSWORD"),
            telegram_token=env("TELEGRAM_TOKEN"),
            allowed_chat_ids=[int(c) for c in chats if c.lstrip("-").isdigit()],
            allowed_forward_to=[a.lower() for a in re.split(r"[,\s]+", env("ALLOWED_FORWARD_TO")) if a],
            inbox=env("MAIL_INBOX", "INBOX"),
            sent=env("MAIL_SENT", "Sent"),
            audit_path=Path(env("AUDIT_PATH", "logs/mail_agent_audit.jsonl")),
            ttl=env_int("PENDING_TTL", DEFAULT_TTL),
            serve_host=env("SERVE_HOST", "127.0.0.1"),
            serve_port=env_int("SERVE_PORT", 8765),
        )


# ---------------------------------------------------------------------------
# Модель письма и утилиты разбора MIME
# ---------------------------------------------------------------------------
@dataclass
class Message:
    folder: str
    uid: str
    subject: str = ""
    from_: str = ""
    to: str = ""
    date: dt.datetime | None = None
    body: str = ""
    raw: bytes = b""          # исходное письмо: из него берём вложения при пересылке

    @property
    def key(self) -> str:
        return f"{self.folder}:{self.uid}"

    @property
    def snippet(self) -> str:
        text = re.sub(r"\s+", " ", self.body).strip()
        return text[:160] + ("…" if len(text) > 160 else "")

    def date_str(self) -> str:
        return self.date.strftime("%d.%m %H:%M") if self.date else "—"

    def one_line(self) -> str:
        return f"[{self.key}] {self.date_str()} · {self.from_[:40]} · {self.subject[:70]}"


def _decode(raw) -> str:
    if raw is None:
        return ""
    try:
        return str(email.header.make_header(email.header.decode_header(raw)))
    except Exception:  # noqa: BLE001 — кривые заголовки встречаются
        return str(raw)


def _html_to_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style).*?</\1>", " ", raw)
    raw = re.sub(r"(?i)<br\s*/?>|</p>", "\n", raw)
    raw = re.sub(r"(?s)<[^>]+>", " ", raw)
    return re.sub(r"[ \t]+", " ", html.unescape(raw))


def parse_message(raw_bytes: bytes, folder: str, uid: str) -> Message:
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    try:
        date = parsedate_to_datetime(msg.get("Date", ""))
        if date.tzinfo:
            date = date.astimezone().replace(tzinfo=None)
    except Exception:  # noqa: BLE001
        date = None

    body = ""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and not part.get_filename():
                try:
                    body = part.get_content()
                    break
                except Exception:  # noqa: BLE001
                    continue
        if not body:
            for part in msg.walk():
                if part.get_content_type() == "text/html":
                    try:
                        body = _html_to_text(part.get_content())
                        break
                    except Exception:  # noqa: BLE001
                        continue
    else:
        try:
            content = msg.get_content()
            body = _html_to_text(content) if msg.get_content_type() == "text/html" else content
        except Exception:  # noqa: BLE001
            body = ""

    return Message(
        folder=folder,
        uid=uid,
        subject=_decode(msg.get("Subject")),
        from_=_decode(msg.get("From")),
        to=_decode(msg.get("To")),
        date=date,
        body=body.strip(),
        raw=raw_bytes,
    )


# ---------------------------------------------------------------------------
# Хранилища письма: реальный IMAP и демо-набор для проверки без почты
# ---------------------------------------------------------------------------
class ImapStore:
    """IMAP только на чтение. Соединение на операцию: для домашнего объёма
    это надёжнее, чем держать полуживой сокет и ловить обрывы."""

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def _connect(self) -> imaplib.IMAP4_SSL:
        client = imaplib.IMAP4_SSL(self.cfg.imap_host, self.cfg.imap_port)
        client.login(self.cfg.user, self.cfg.password)
        return client

    def folders(self) -> list[str]:
        with self._connect() as client:
            status, data = client.list()
            if status != "OK":
                return []
            names = []
            for item in data or []:
                text = item.decode(errors="replace") if isinstance(item, bytes) else str(item)
                match = re.search(r'"([^"]+)"\s*$', text) or re.search(r"\s(\S+)\s*$", text)
                if match:
                    names.append(match.group(1))
            return names

    def _recent_raw(self, folder: str, limit: int) -> list[tuple[str, bytes]]:
        out: list[tuple[str, bytes]] = []
        with self._connect() as client:
            status, _ = client.select(folder, readonly=True)
            if status != "OK":
                return []
            status, data = client.uid("SEARCH", None, "ALL")
            if status != "OK" or not data or not data[0]:
                return []
            uids = data[0].split()[-limit:]
            if not uids:
                return []
            status, fetched = client.uid("FETCH", b",".join(uids), "(BODY.PEEK[])")
            if status != "OK":
                return []
            for item in fetched or []:
                if isinstance(item, tuple) and len(item) == 2:
                    head, payload = item
                    match = re.search(rb"UID (\d+)", head or b"")
                    if match:
                        out.append((match.group(1).decode(), payload))
        out.sort(key=lambda pair: int(pair[0]))
        return out

    def recent(self, folder: str, limit: int = 20) -> list[Message]:
        raws = self._recent_raw(folder, min(limit, RECENT_SCAN))
        messages = [parse_message(payload, folder, uid) for uid, payload in raws]
        messages.sort(key=lambda m: m.date or dt.datetime.min, reverse=True)
        return messages[:limit]

    def search(self, query: str, folder: str, limit: int = 10) -> list[Message]:
        # Локальная фильтрация вместо IMAP SEARCH: не ломается на кодировках
        # и не зависит от поддержки CHARSET UTF-8 конкретным сервером.
        needle = query.lower().strip()
        raws = self._recent_raw(folder, RECENT_SCAN)
        found = []
        for uid, payload in raws:
            msg = parse_message(payload, folder, uid)
            haystack = f"{msg.subject} {msg.from_} {msg.to} {msg.body}".lower()
            if needle in haystack:
                found.append(msg)
        found.sort(key=lambda m: m.date or dt.datetime.min, reverse=True)
        return found[:limit]

    def fetch(self, folder: str, uid: str) -> Message | None:
        with self._connect() as client:
            status, _ = client.select(folder, readonly=True)
            if status != "OK":
                return None
            status, data = client.uid("FETCH", uid, "(BODY.PEEK[])")
            if status != "OK" or not data:
                return None
            for item in data:
                if isinstance(item, tuple) and len(item) == 2:
                    return parse_message(item[1], folder, uid)
        return None


class DemoStore:
    """Набор писем в памяти: позволяет проверить всю логику без почтового ящика."""

    def __init__(self) -> None:
        base = dt.datetime.now() - dt.timedelta(hours=6)
        self._messages: list[Message] = [
            Message("INBOX", "101", "Счёт №4821 на оплату услуг связи",
                    "Бухгалтерия ООО Ромашка <buh@romashka.ru>", "me@work.ru",
                    base, "Добрый день! Направляем счёт на 12 500 руб. Оплатить до 28.12.2026."),
            Message("INBOX", "102", "Договор поставки №17/2026 — правки",
                    "Иванов И.И. <ivanov@postavshik.ru>", "me@work.ru",
                    base + dt.timedelta(hours=1), "Во вложении версия договора с нашими правками. Просим согласовать до пятницы."),
            Message("INBOX", "103", "Техэксперт: обновление базы за декабрь",
                    "Техэксперт <no-reply@techexpert.ru>", "me@work.ru",
                    base + dt.timedelta(hours=3), "Доступна обновлённая база законодательства. Установка через модуль обновления."),
            Message("Sent", "201", "Re: Счёт №4821 на оплату услуг связи",
                    "me@work.ru", "Бухгалтерия ООО Ромашка <buh@romashka.ru>",
                    base + dt.timedelta(hours=2), "Счёт получил, оплатим в срок. Спасибо."),
            Message("Sent", "202", "Согласование договора №17/2026",
                    "me@work.ru", "Иванов И.И. <ivanov@postavshik.ru>",
                    base + dt.timedelta(hours=4), "Правки в целом принимаем, кроме пункта 4.3 — обсудим завтра."),
        ]

    def folders(self) -> list[str]:
        return ["INBOX", "Sent"]

    def recent(self, folder: str, limit: int = 20) -> list[Message]:
        items = [m for m in self._messages if m.folder.lower() == folder.lower()]
        items.sort(key=lambda m: m.date or dt.datetime.min, reverse=True)
        return items[:limit]

    def search(self, query: str, folder: str, limit: int = 10) -> list[Message]:
        needle = query.lower().strip()
        return [m for m in self.recent(folder, 999)
                if needle in f"{m.subject} {m.from_} {m.to} {m.body}".lower()][:limit]

    def fetch(self, folder: str, uid: str) -> Message | None:
        for msg in self._messages:
            if msg.folder.lower() == folder.lower() and msg.uid == uid:
                return msg
        return None


# ---------------------------------------------------------------------------
# Отправка (пересылка) письма
# ---------------------------------------------------------------------------
class SmtpMailer:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    def send(self, msg: EmailMessage) -> None:
        context = ssl.create_default_context()
        if self.cfg.smtp_port == 587:
            with smtplib.SMTP(self.cfg.smtp_host, self.cfg.smtp_port, timeout=60) as smtp:
                smtp.starttls(context=context)
                smtp.login(self.cfg.user, self.cfg.password)
                smtp.send_message(msg)
        else:
            with smtplib.SMTP_SSL(self.cfg.smtp_host, self.cfg.smtp_port,
                                  timeout=60, context=context) as smtp:
                smtp.login(self.cfg.user, self.cfg.password)
                smtp.send_message(msg)


class DemoMailer:
    def __init__(self) -> None:
        self.sent: list[EmailMessage] = []

    def send(self, msg: EmailMessage) -> None:
        self.sent.append(msg)


def build_forward(original: Message, to_addr: str, sender: str) -> EmailMessage:
    out = EmailMessage()
    out["Subject"] = f"Fwd: {original.subject}"[:250]
    out["From"] = sender
    out["To"] = to_addr
    out["Date"] = formatdate(localtime=True)
    body = (
        f"--- Переслано агентом ---\n"
        f"От: {original.from_}\n"
        f"Кому: {original.to}\n"
        f"Дата: {original.date_str()}\n"
        f"Папка: {original.folder}\n\n"
        f"{original.body}\n"
    )
    out.set_content(body[:100_000])

    # Вложения переносим как есть: счёт без PDF бесполезен.
    if original.raw:
        total = 0
        try:
            parsed = email.message_from_bytes(original.raw, policy=email.policy.default)
        except Exception:  # noqa: BLE001
            parsed = None
        for part in (parsed.walk() if parsed else []):
            filename = part.get_filename()
            if not filename:
                continue
            payload = part.get_payload(decode=True) or b""
            total += len(payload)
            if total > MAX_ATTACH_TOTAL:
                out.set_content(body[:100_000] + "\n\n[вложения пропущены: превышен лимит]")
                break
            try:
                out.add_attachment(
                    payload,
                    maintype=part.get_content_maintype(),
                    subtype=part.get_content_subtype(),
                    filename=filename,
                )
            except Exception:  # noqa: BLE001 — битое вложение не должно срывать пересылку
                continue
    return out


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------
class Telegram:
    def __init__(self, token: str):
        self.token = token
        self.base = f"https://api.telegram.org/bot{token}"

    def call(self, method: str, payload: dict, timeout: int = 40) -> dict:
        data = json.dumps(payload).encode()
        req = urllib.request.Request(
            f"{self.base}/{method}", data=data,
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())

    def send(self, chat_id: int, text: str) -> None:
        for chunk in [text[i:i + MAX_TG] for i in range(0, len(text), MAX_TG)] or [""]:
            self.call("sendMessage", {"chat_id": chat_id, "text": chunk,
                                      "disable_web_page_preview": True})

    def updates(self, offset: int | None, timeout: int = 25) -> list[dict]:
        payload = {"timeout": timeout}
        if offset is not None:
            payload["offset"] = offset
        result = self.call("getUpdates", payload, timeout=timeout + 15)
        return result.get("result", [])


class FakeTelegram:
    """Для тестов: вместо сети — список исходящих сообщений."""

    def __init__(self) -> None:
        self.outbox: list[tuple[int, str]] = []

    def send(self, chat_id: int, text: str) -> None:
        self.outbox.append((chat_id, text))

    def last(self) -> str:
        return self.outbox[-1][1] if self.outbox else ""


# ---------------------------------------------------------------------------
# Приложение: команды
# ---------------------------------------------------------------------------
HELP = """Команды:
/in [n] — последние входящие
/out [n] — последние исходящие
/find <текст> — поиск по теме, отправителю и телу
/show <папка:uid> — письмо целиком
/send <папка:uid> — подготовить пересылку на ваш личный адрес
/confirm <код> — подтвердить пересылку
/status — состояние подключений
/log — последние действия
/help — эта справка"""


class App:
    def __init__(self, cfg: Config, store, mailer, telegram):
        self.cfg = cfg
        self.store = store
        self.mailer = mailer
        self.tg = telegram
        self.pending: dict[str, dict] = {}

    # --- журнал -----------------------------------------------------------
    def audit(self, action: str, **fields) -> None:
        record = {"ts": dt.datetime.now().isoformat(timespec="seconds"),
                  "action": action, **fields}
        try:
            self.cfg.audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self.cfg.audit_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            pass

    # --- обработка текста -------------------------------------------------
    def handle(self, chat_id: int, text: str) -> str:
        if self.cfg.allowed_chat_ids and chat_id not in self.cfg.allowed_chat_ids:
            self.audit("denied", chat_id=chat_id, text=text[:200])
            return "Доступ запрещён."

        parts = text.strip().split(maxsplit=1)
        if not parts:
            return HELP
        command = parts[0].lower().lstrip("/")
        arg = parts[1].strip() if len(parts) > 1 else ""

        handlers = {
            "start": lambda: HELP,
            "help": lambda: HELP,
            "in": lambda: self.cmd_list(self.cfg.inbox, arg),
            "out": lambda: self.cmd_list(self.cfg.sent, arg),
            "find": lambda: self.cmd_find(arg),
            "show": lambda: self.cmd_show(arg),
            "send": lambda: self.cmd_send(arg),
            "confirm": lambda: self.cmd_confirm(arg),
            "status": self.cmd_status,
            "log": self.cmd_log,
        }
        handler = handlers.get(command)
        if handler is None:
            return "Не понимаю команду.\n\n" + HELP
        try:
            return handler()
        except Exception as exc:  # noqa: BLE001 — бот не должен падать
            self.audit("error", command=command, error=str(exc))
            return f"Ошибка: {exc}"

    def _count(self, arg: str, default: int = 7) -> int:
        try:
            return max(1, min(int(arg), 20))
        except (TypeError, ValueError):
            return default

    def cmd_list(self, folder: str, arg: str) -> str:
        limit = self._count(arg)
        messages = self.store.recent(folder, limit)
        if not messages:
            return f"В папке {folder} пусто (или папка называется иначе — см. /status)."
        title = "Входящие" if folder == self.cfg.inbox else "Исходящие"
        lines = [f"*{title}* (последние {len(messages)}):"] + [m.one_line() for m in messages]
        lines.append("\n/show <папка:uid> — прочитать, /send <папка:uid> — переслать")
        return "\n".join(lines)

    def cmd_find(self, arg: str) -> str:
        if not arg:
            return "Использование: /find счёт Ромашка"
        hits = self.store.search(arg, self.cfg.inbox) + self.store.search(arg, self.cfg.sent)
        if not hits:
            return f"Ничего не найдено по «{arg}»."
        hits.sort(key=lambda m: m.date or dt.datetime.min, reverse=True)
        lines = [f"Найдено {len(hits)} по «{arg}»:"] + [m.one_line() for m in hits[:15]]
        return "\n".join(lines)

    def _split_ref(self, ref: str) -> tuple[str, str]:
        if ":" not in ref:
            raise ValueError("нужен формат папка:uid, например INBOX:101")
        folder, uid = ref.split(":", 1)
        return folder.strip(), uid.strip()

    def cmd_show(self, arg: str) -> str:
        if not arg:
            return "Использование: /show INBOX:101"
        folder, uid = self._split_ref(arg)
        msg = self.store.fetch(folder, uid)
        if msg is None:
            return f"Письмо {arg} не найдено."
        body = msg.body[:BODY_PREVIEW] + ("…" if len(msg.body) > BODY_PREVIEW else "")
        return (f"*{msg.subject}*\nОт: {msg.from_}\nКому: {msg.to}\n"
                f"Дата: {msg.date_str()} · {msg.folder}\n\n{body}")

    def cmd_send(self, arg: str) -> str:
        if not arg:
            return "Использование: /send INBOX:101"
        if not self.cfg.allowed_forward_to:
            return "Не настроен ALLOWED_FORWARD_TO — пересылка запрещена."
        folder, uid = self._split_ref(arg)
        msg = self.store.fetch(folder, uid)
        if msg is None:
            return f"Письмо {arg} не найдено."
        code = secrets.token_hex(3).upper()
        target = self.cfg.allowed_forward_to[0]
        self.pending[code] = {
            "folder": folder, "uid": uid, "to": target,
            "created": time.time(), "chat_id": None,
        }
        self.audit("send_requested", key=msg.key, to=target)
        return (f"Переслать «{msg.subject[:60]}» на {target}?\n"
                f"Подтвердите в течение {self.cfg.ttl // 60} мин: /confirm {code}")

    def cmd_confirm(self, arg: str) -> str:
        code = arg.strip().upper()
        entry = self.pending.pop(code, None)
        if entry is None:
            return "Код не найден или уже использован."
        if time.time() - entry["created"] > self.cfg.ttl:
            self.audit("send_expired", code=code)
            return "Срок действия кода истёк, повторите /send."
        if entry["to"].lower() not in self.cfg.allowed_forward_to:
            self.audit("send_refused_address", to=entry["to"])
            return "Адрес получателя не в белом списке."

        msg = self.store.fetch(entry["folder"], entry["uid"])
        if msg is None:
            return "Письмо исчезло из ящика."
        mail = build_forward(msg, entry["to"], self.cfg.user)
        self.mailer.send(mail)
        self.audit("sent", key=msg.key, to=entry["to"], subject=msg.subject[:120])
        return f"Переслано на {entry['to']}: «{msg.subject[:60]}»"

    def cmd_status(self) -> str:
        try:
            folders = self.store.folders()
        except Exception as exc:  # noqa: BLE001
            folders = f"ошибка: {exc}"
        mode = "демо (без почты)" if self.cfg.mode == "demo" else "IMAP"
        return (f"Режим: {mode}\nЯщик: {self.cfg.user or '—'}\n"
                f"Входящие: {self.cfg.inbox} · Исходящие: {self.cfg.sent}\n"
                f"Папки: {', '.join(folders) if isinstance(folders, list) else folders}\n"
                f"Пересылка разрешена на: {', '.join(self.cfg.allowed_forward_to) or '—'}\n"
                f"Разрешённых чатов: {len(self.cfg.allowed_chat_ids)}")

    def cmd_log(self) -> str:
        path = self.cfg.audit_path
        if not path.exists():
            return "Журнал пуст."
        lines = path.read_text(encoding="utf-8").strip().splitlines()[-10:]
        out = []
        for line in lines:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            out.append(f"{rec.get('ts', '')} · {rec.get('action', '')} · "
                       f"{rec.get('key', rec.get('to', rec.get('chat_id', '')))}")
        return "Последние действия:\n" + "\n".join(out or ["—"])

    # --- длинный поллинг --------------------------------------------------
    def run_bot(self) -> None:
        offset = None
        print("Бот запущен. Ctrl+C — остановить.", flush=True)
        while True:
            try:
                for update in self.tg.updates(offset):
                    offset = update["update_id"] + 1
                    message = update.get("message") or {}
                    chat_id = (message.get("chat") or {}).get("id")
                    text = message.get("text") or ""
                    if chat_id is None or not text:
                        continue
                    self.tg.send(chat_id, self.handle(chat_id, text))
            except KeyboardInterrupt:
                print("Остановлено.")
                return
            except Exception as exc:  # noqa: BLE001 — сеть отваливается регулярно
                print(f"ошибка поллинга: {exc}", file=sys.stderr, flush=True)
                time.sleep(5)


# ---------------------------------------------------------------------------
# Локальный веб-просмотрщик (на компьютере)
# ---------------------------------------------------------------------------
PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8">
<title>Почта — локальный просмотрщик</title>
<style>
 body{{font:15px/1.5 system-ui,Segoe UI,Arial;margin:0;background:#f6f7f9;color:#111}}
 header{{padding:14px 20px;background:#fff;border-bottom:1px solid #e3e5e8;position:sticky;top:0}}
 h1{{font-size:17px;margin:0 0 8px}}
 form{{display:flex;gap:8px}}
 input[type=search]{{flex:1;padding:7px 10px;border:1px solid #ccc;border-radius:6px}}
 button{{padding:7px 14px;border:0;border-radius:6px;background:#2563eb;color:#fff;cursor:pointer}}
 nav a{{margin-right:14px;color:#2563eb;text-decoration:none;font-size:14px}}
 main{{max-width:900px;margin:18px auto;padding:0 16px}}
 .item{{background:#fff;border:1px solid #e3e5e8;border-radius:8px;padding:12px 14px;margin-bottom:8px}}
 .meta{{font-size:13px;color:#666}}
 .body{{white-space:pre-wrap;margin-top:10px}}
 .tag{{background:#eef2ff;color:#3730a3;border-radius:4px;padding:1px 6px;font-size:12px}}
</style>
<header><h1>Почта — локальный просмотрщик</h1>
<nav><a href="/">Входящие</a><a href="/?folder={sent}">Исходящие</a></nav>
<form method="get"><input type="hidden" name="folder" value="{folder}">
<input type="search" name="q" value="{q}" placeholder="поиск по теме, отправителю, телу">
<button>Найти</button></form></header>
<main>{content}</main></html>"""


def render_list(messages: list[Message], folder: str, query: str, sent: str) -> str:
    if not messages:
        content = "<p>Ничего не найдено.</p>"
    else:
        blocks = []
        for msg in messages:
            body = html.escape(msg.body[:1500])
            blocks.append(
                f'<div class="item"><div><b>{html.escape(msg.subject or "(без темы)")}</b></div>'
                f'<div class="meta">{html.escape(msg.from_)} · {msg.date_str()} · '
                f'<span class="tag">{html.escape(msg.key)}</span></div>'
                f'<div class="body">{body}</div></div>')
        content = "".join(blocks)
    return PAGE.format(sent=sent, folder=html.escape(folder), q=html.escape(query), content=content)


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            params = urllib.parse.parse_qs(parsed.query)
            folder = (params.get("folder") or [app.cfg.inbox])[0]
            query = (params.get("q") or [""])[0].strip()

            allowed_folders = {app.cfg.inbox, app.cfg.sent}
            if folder not in allowed_folders:
                folder = app.cfg.inbox

            try:
                messages = app.store.search(query, folder, 50) if query else app.store.recent(folder, 50)
                body = render_list(messages, folder, query, app.cfg.sent)
                status = 200
            except Exception as exc:  # noqa: BLE001
                body = f"<p>Ошибка чтения почты: {html.escape(str(exc))}</p>"
                status = 500

            payload = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    return Handler


def run_server(app: App) -> None:
    server = ThreadingHTTPServer((app.cfg.serve_host, app.cfg.serve_port), make_handler(app))
    print(f"Просмотрщик: http://{app.cfg.serve_host}:{app.cfg.serve_port}  (Ctrl+C — стоп)",
          flush=True)
    if app.cfg.serve_host not in {"127.0.0.1", "localhost"}:
        print("ВНИМАНИЕ: сервер слушает не localhost. Не делайте так без VPN.", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Остановлено.")
    finally:
        server.server_close()


# ---------------------------------------------------------------------------
# Сборка приложения и CLI
# ---------------------------------------------------------------------------
def build_app(cfg: Config, *, telegram=None, store=None, mailer=None) -> App:
    if store is None:
        store = DemoStore() if cfg.mode == "demo" else ImapStore(cfg)
    if mailer is None:
        mailer = DemoMailer() if cfg.mode == "demo" else SmtpMailer(cfg)
    if telegram is None:
        telegram = Telegram(cfg.telegram_token)
    return App(cfg, store, mailer, telegram)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Почтовый агент: IMAP + Telegram + локальный просмотрщик")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--scan", action="store_true", help="напечатать последние письма в консоль")
    group.add_argument("--serve", action="store_true", help="локальный веб-просмотрщик")
    group.add_argument("--bot", action="store_true", help="запустить Telegram-бота")
    group.add_argument("--demo-command", metavar="TEXT", help="выполнить команду локально (отладка)")
    parser.add_argument("--folder", default=None, help="папка для --scan")
    parser.add_argument("--port", type=int, default=None, help="порт просмотрщика")
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass

    cfg = Config.from_env()
    if args.port:
        cfg.serve_port = args.port

    if cfg.mode != "demo" and not (cfg.imap_host and cfg.user and cfg.password):
        print("Не заданы IMAP_HOST / MAIL_USER / MAIL_PASSWORD (см. docs/email-agent.md).",
              file=sys.stderr)
        return 2

    if args.scan:
        store = DemoStore() if cfg.mode == "demo" else ImapStore(cfg)
        for folder in [args.folder or cfg.inbox, cfg.sent]:
            print(f"\n=== {folder} ===")
            try:
                for msg in store.recent(folder, 10):
                    print(msg.one_line())
                    print(f"    {msg.snippet}")
            except Exception as exc:  # noqa: BLE001
                print(f"  ошибка: {exc}")
        return 0

    if args.demo_command:
        app = build_app(cfg, telegram=FakeTelegram())
        chat = cfg.allowed_chat_ids[0] if cfg.allowed_chat_ids else 1
        print(app.handle(chat, args.demo_command))
        return 0

    app = build_app(cfg)
    if args.serve:
        run_server(app)
        return 0

    if not cfg.telegram_token:
        print("Не задан TELEGRAM_TOKEN (см. docs/email-agent.md).", file=sys.stderr)
        return 2
    if not cfg.allowed_chat_ids:
        print("Не задан ALLOWED_CHAT_IDS — бот не должен быть открыт всем.", file=sys.stderr)
        return 2
    app.run_bot()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
