#!/usr/bin/env python3
"""mail_agent.py — просмотр рабочей почты и пересылка писем по команде с телефона.

Что умеет:
  * читает почту по IMAP (входящие и исходящие), ищет по теме/отправителю/тексту;
  * отдаёт список писем в Telegram-бота -> «просмотрщик входящих и исходящих с телефона»;
  * по команде пересылает выбранное письмо на личный адрес через SMTP;
  * свой веб-интерфейс (PWA для телефона) + просмотрщик почты (`--web`).

Каналы управления (любой на выбор, логика общая):
  * `--web`  — свой веб-интерфейс (PWA) для телефона, без сторонних сервисов;
  * `--max`  — бот в мессенджере MAX (platform-api2.max.ru);
  * `--bot`  — бот в Telegram, если он доступен.

Все каналы работают long-polling'ом: исходящих соединений из вашей сети нет,
открытые порты и домен не нужны.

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
  set MAIL_TOKEN=длинная-случайная-строка
  python scripts/mail_agent.py --web           # http://127.0.0.1:8765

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
import socket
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

# Exchange и разные клиенты называют исходящие по-разному
SENT_FOLDER_CANDIDATES = (
    "Отправленные", "Sent", "Sent Items", "Sent Messages",
    "Отправлено", "Исходящие", "[Gmail]/Sent Mail",
)


def pick_folder(names: list[str], preferred: str,
                candidates: tuple[str, ...] = SENT_FOLDER_CANDIDATES) -> str:
    """Выбрать реальное имя папки: точное совпадение, потом типовые варианты.

    Нужно потому, что папка «Отправленные» в русском Exchange называется
    «Отправленные», в английском — «Sent Items», а в Gmail — «[Gmail]/Sent Mail».
    """
    if not names:
        return preferred
    if preferred in names:
        return preferred
    lowered = {name.lower(): name for name in names}
    if preferred.lower() in lowered:
        return lowered[preferred.lower()]
    for candidate in candidates:
        if candidate.lower() in lowered:
            return lowered[candidate.lower()]
    return preferred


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
    web_token: str = ""
    max_token: str = ""

    # --- пути и файл настроек -------------------------------------------
    @staticmethod
    def default_path() -> Path:
        """%APPDATA%\\MailAgent\\config.json на Windows, ~/.mail_agent/config.json иначе.

        Файл лежит в профиле пользователя: другие учётные записи Windows его не видят.
        Пароль хранится в открытом виде — используйте пароль приложения, не основной.
        """
        if os.name == "nt":
            base = Path(os.environ.get("APPDATA") or Path.home())
            return base / "MailAgent" / "config.json"
        return Path.home() / ".mail_agent" / "config.json"

    _ENV_MAP = {
        "MAIL_MODE": ("mode", str),
        "IMAP_HOST": ("imap_host", str),
        "IMAP_PORT": ("imap_port", int),
        "SMTP_HOST": ("smtp_host", str),
        "SMTP_PORT": ("smtp_port", int),
        "MAIL_USER": ("user", str),
        "MAIL_PASSWORD": ("password", str),
        "TELEGRAM_TOKEN": ("telegram_token", str),
        "MAX_TOKEN": ("max_token", str),
        "MAIL_TOKEN": ("web_token", str),
        "MAIL_INBOX": ("inbox", str),
        "MAIL_SENT": ("sent", str),
        "SERVE_HOST": ("serve_host", str),
        "SERVE_PORT": ("serve_port", int),
        "PENDING_TTL": ("ttl", int),
        "AUDIT_PATH": ("audit_path", Path),
    }

    def apply_env(self) -> "Config":
        """Переменные окружения поверх значений из файла: env всегда главнее."""
        self.imap_host = normalize_host(self.imap_host)
        self.smtp_host = normalize_host(self.smtp_host)
        for env_name, (field_name, caster) in self._ENV_MAP.items():
            raw = os.environ.get(env_name)
            if raw is None or not raw.strip():
                continue
            try:
                setattr(self, field_name, caster(raw.strip()))
            except (TypeError, ValueError):
                continue
        chats = [c for c in re.split(r"[,\s]+", os.environ.get("ALLOWED_CHAT_IDS", "").strip()) if c]
        if chats:
            self.allowed_chat_ids = [int(c) for c in chats if c.lstrip("-").isdigit()]
        fwd = [a for a in re.split(r"[,\s]+", os.environ.get("ALLOWED_FORWARD_TO", "").strip()) if a]
        if fwd:
            self.allowed_forward_to = [a.lower() for a in fwd]
        return self

    @staticmethod
    def from_env() -> "Config":
        return Config().apply_env()

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        """Настройки: по умолчанию -> файл (если есть) -> переменные окружения."""
        cfg = cls()
        config_path = Path(path) if path else cls.default_path()
        if config_path.exists():
            try:
                data = json.loads(config_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                data = {}
            for key, value in data.items():
                if hasattr(cfg, key) and key != "audit_path":
                    setattr(cfg, key, value)
            if isinstance(data.get("audit_path"), str):
                cfg.audit_path = Path(data["audit_path"])
        return cfg.apply_env()

    def to_dict(self) -> dict:
        data = {}
        for key, value in self.__dict__.items():
            data[key] = str(value) if isinstance(value, Path) else value
        return data

    def save(self, path: Path | None = None) -> Path:
        config_path = Path(path) if path else self.default_path()
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        try:                      # на Windows прячем файл от других пользователей
            if os.name == "nt":
                os.chmod(config_path, 0o600)
        except OSError:
            pass
        return config_path


# ---------------------------------------------------------------------------
# Проверка настроек: имена хостов, подключение, вход
# ---------------------------------------------------------------------------
def normalize_host(value: str) -> str:
    """Привести имя сервера к виду, который точно разрешается.

    Люди копируют из документации «https://mail.company.ru/», вставляют с
    пробелом или точкой на конце — и Python падает с getaddrinfo failed.
    """
    host = (value or "").strip()
    host = re.sub(r"^[a-z][a-z0-9+.-]*://", "", host, flags=re.I)   # http:// https://
    host = host.split("/")[0].split("?")[0].strip()
    host = host.replace(" ", "").replace("\u00a0", "")
    host = host.rstrip(".")                                          # FQDN с точкой
    host = re.sub(r":[0-9]+$", "", host)                             # «host:993» в поле хоста
    return host.lower()


def describe_dns_error(host: str) -> str:
    if not host:
        return "Не указан сервер."
    if " " in host:
        return "В имени сервера есть пробел: «" + host + "». Уберите пробелы."
    if "://" in host:
        return "В имени сервера осталась схема: «" + host + "». Нужно только имя, без https://"
    return ("Имя «" + host + "» не разрешается через DNS.\n"
            "Проверьте: 1) нет ли опечатки; 2) вы в корпоративной сети или VPN; "
            "3) верное ли имя сервера посоветовал ИТ.")


def _probe_imap_login(host: str, port: int, user: str, password: str,
                      timeout: float = 8.0) -> tuple[bool, str, list[str]]:
    """Проверить вход и вернуть (успех, текст ошибки/пояснение, папки)."""
    client = None
    try:
        client = imaplib.IMAP4_SSL(host, port, timeout=timeout)
        caps = " ".join(getattr(client, "capabilities", ())).upper()
        try:
            client.login(user, password)
        except imaplib.IMAP4.error as exc:
            text = str(exc)
            lowered = text.lower()
            if "logindisabled" in lowered or "privacyrequired" in lowered or "NTLM" in caps:
                return (False,
                        "сервер не принимает вход по паролю (только NTLM/OAuth). "
                        "Ответ: " + text[:120], [])
            if "authenticationfailed" in lowered or "invalid" in lowered or "failed" in lowered:
                return (False,
                        "сервер отклонил логин или пароль.\n"
                        "Проверьте формат логина: сначала «логин@домен», затем «ДОМЕН\\логин».\n"
                        "Ответ сервера: " + text[:120], [])
            return False, "ошибка входа: " + text[:160], []

        folders: list[str] = []
        status, data = client.list()
        if status == "OK":
            for item in data or []:
                text = item.decode(errors="replace") if isinstance(item, bytes) else str(item)
                match = re.search(r'"([^"]+)"\s*$', text)
                if match:
                    folders.append(match.group(1))
        return True, "вход выполнен", folders
    except Exception as exc:  # noqa: BLE001
        return False, type(exc).__name__ + ": " + str(exc), []
    finally:
        if client is not None:
            try:
                client.logout()
            except Exception:  # noqa: BLE001
                pass


def diagnose_connection(cfg: "Config", check_login: bool = True) -> str:
    """Понятный отчёт вместо «getaddrinfo failed». Используется кнопкой «Проверить»."""
    host = normalize_host(cfg.imap_host)
    port = int(cfg.imap_port or 993)
    smtp_host = normalize_host(cfg.smtp_host)
    smtp_port = int(cfg.smtp_port or 587)

    lines: list[str] = [
        "Режим: " + ("демо (без почты)" if cfg.mode == "demo" else "IMAP"),
        f"IMAP: {host or '—'}:{port}",
        f"SMTP: {smtp_host or '—'}:{smtp_port}",
        "Логин: " + (cfg.user or "—"),
        "Пароль: " + ("задан" if cfg.password else "НЕ задан"),
        f"Папки: {cfg.inbox} / {cfg.sent}",
        "",
    ]

    if not host:
        lines.append("ИТОГ: не указан IMAP-сервер. Заполните поле «IMAP-сервер».")
        return "\n".join(lines)

    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
        addresses = sorted({info[4][0] for info in infos})
        lines.append("1) DNS: имя разрешается в " + ", ".join(addresses) + " — ок")
    except socket.gaierror as exc:
        lines.append(f"1) DNS: ОШИБКА ({exc})")
        lines.append(describe_dns_error(cfg.imap_host))
        lines.append("")
        lines.append("ИТОГ: имя сервера не разрешается — до входа дело не дошло.")
        return "\n".join(lines)

    try:
        with socket.create_connection((host, port), timeout=8):
            pass
        lines.append(f"2) Порт {port}: открыт — ок")
    except OSError as exc:
        lines.append(f"2) Порт {port}: не открывается ({exc})")
        lines.append("")
        lines.append("ИТОГ: порт закрыт. Проверьте VPN или корпоративную сеть.")
        return "\n".join(lines)

    if smtp_host:
        try:
            with socket.create_connection((smtp_host, smtp_port), timeout=8):
                lines.append(f"3) SMTP {smtp_host}:{smtp_port}: доступен — ок")
        except OSError as exc:
            lines.append(f"3) SMTP {smtp_host}:{smtp_port}: недоступен ({exc})")
            lines.append("   Попробуйте порт 465 вместо 587.")

    if not check_login:
        return "\n".join(lines)

    if not cfg.user or not cfg.password:
        lines.append("4) Вход: пропущен — не задан логин или пароль")
        lines.append("")
        lines.append("ИТОГ: заполните логин и пароль.")
        return "\n".join(lines)

    ok, message, folders = _probe_imap_login(host, port, cfg.user, cfg.password)
    lines.append("4) Вход: " + ("ок" if ok else "ОШИБКА") + " — " + message)
    if folders:
        lines.append(f"   Папки ({len(folders)}): " + ", ".join(folders[:8]))
        chosen = pick_folder(folders, cfg.sent)
        if chosen != cfg.sent:
            lines.append(f"   Папка исходящих будет: {chosen}")
    lines.append("")
    lines.append("ИТОГ: " + ("всё работает, можно читать почту."
                             if ok else "смотрите пункт 4 — там причина."))
    return "\n".join(lines)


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

    def _resolve(self, folder: str) -> str:
        """Если папки с таким именем нет — подобрать типовое (Отправленные/Sent...)."""
        try:
            return pick_folder(self.folders(), folder)
        except Exception:  # noqa: BLE001 — не смогли узнать список, работаем как есть
            return folder

    def recent(self, folder: str, limit: int = 20) -> list[Message]:
        folder = self._resolve(folder)
        raws = self._recent_raw(folder, min(limit, RECENT_SCAN))
        messages = [parse_message(payload, folder, uid) for uid, payload in raws]
        messages.sort(key=lambda m: m.date or dt.datetime.min, reverse=True)
        return messages[:limit]

    def search(self, query: str, folder: str, limit: int = 10) -> list[Message]:
        # Локальная фильтрация вместо IMAP SEARCH: не ломается на кодировках
        # и не зависит от поддержки CHARSET UTF-8 конкретным сервером.
        needle = query.lower().strip()
        folder = self._resolve(folder)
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

    def poll(self, cursor) -> tuple[list[tuple[int, str]], object]:
        out: list[tuple[int, str]] = []
        for update in self.updates(cursor):
            cursor = update["update_id"] + 1
            message = update.get("message") or {}
            chat_id = (message.get("chat") or {}).get("id")
            text = message.get("text") or ""
            if chat_id is not None and text:
                out.append((chat_id, text))
        return out, cursor


class Max:
    """Канал через мессенджер MAX (platform-api2.max.ru).

    Токен передаётся ТОЛЬКО в заголовке Authorization (без Bearer) — в адресе
    его передавать больше нельзя. Long polling — режим для разработки:
    официально MAX требует webhook для постоянной работы.
    """

    MAX_TEXT = 3900          # лимит MAX — 4000 символов на сообщение
    BASE = "https://platform-api2.max.ru"

    def __init__(self, token: str, base: str | None = None):
        self.token = token
        self.base = (base or self.BASE).rstrip("/")

    def _call(self, method: str, path: str, payload: dict | None = None,
              params: dict | None = None, timeout: int = 40) -> dict:
        url = f"{self.base}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(
            url, data=data, method=method,
            headers={"Authorization": self.token, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}

    def me(self) -> dict:
        return self._call("GET", "/me", timeout=20)

    def send(self, chat_id: int, text: str) -> None:
        for start in range(0, max(len(text), 1), self.MAX_TEXT):
            chunk = text[start:start + self.MAX_TEXT] or " "
            self._call("POST", "/messages", {"text": chunk},
                       params={"user_id": chat_id, "disable_link_preview": "true"},
                       timeout=30)

    def poll(self, cursor) -> tuple[list[tuple[int, str]], object]:
        params = {"timeout": 30, "types": "message_created"}
        if cursor is not None:
            params["marker"] = cursor
        data = self._call("GET", "/updates", params=params, timeout=40)
        out: list[tuple[int, str]] = []
        for update in data.get("updates") or []:
            if update.get("update_type") != "message_created":
                continue
            message = update.get("message") or {}
            user_id = (message.get("sender") or {}).get("user_id")
            text = (message.get("body") or {}).get("text") or ""
            if user_id is not None and text:
                out.append((int(user_id), text))
        return out, data.get("marker", cursor)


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
        if chat_id and self.cfg.allowed_chat_ids and chat_id not in self.cfg.allowed_chat_ids:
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
        cursor = None
        print(f"Канал: {type(self.tg).__name__}. Ctrl+C — остановить.", flush=True)
        while True:
            try:
                messages, cursor = self.tg.poll(cursor)
                for chat_id, text in messages:
                    self.audit("command", chat=chat_id, text=text[:200])
                    self.tg.send(chat_id, self.handle(chat_id, text))
            except KeyboardInterrupt:
                print("Остановлено.")
                return
            except Exception as exc:  # noqa: BLE001 — сеть отваливается регулярно
                print(f"ошибка поллинга: {exc}", file=sys.stderr, flush=True)
                time.sleep(5)


# ---------------------------------------------------------------------------
# Свой веб-интерфейс вместо мессенджера: PWA для телефона + просмотрщик почты
# ---------------------------------------------------------------------------
CHAT_PAGE = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#1f2937">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Почта">
<link rel="manifest" href="/manifest.webmanifest">
<link rel="icon" href="/icon.svg" type="image/svg+xml">
<title>Почтовый агент</title>
<style>
 *{box-sizing:border-box}
 body{font:16px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;margin:0;
      background:#f3f4f6;color:#111827;height:100dvh;display:flex;flex-direction:column}
 header{background:#1f2937;color:#fff;padding:12px 16px;display:flex;align-items:center;gap:10px}
 header b{font-size:16px;font-weight:600}
 header a{color:#c7d2fe;text-decoration:none;font-size:13px;margin-left:auto}
 #log{flex:1;overflow-y:auto;padding:14px 12px;display:flex;flex-direction:column;gap:10px}
 .me,.bot{max-width:88%;padding:10px 13px;border-radius:14px;white-space:pre-wrap;word-break:break-word}
 .me{align-self:flex-end;background:#2563eb;color:#fff;border-bottom-right-radius:4px}
 .bot{align-self:flex-start;background:#fff;border:1px solid #e5e7eb;border-bottom-left-radius:4px}
 .bot.err{background:#fef2f2;border-color:#fecaca;color:#991b1b}
 .chips{display:flex;gap:8px;overflow-x:auto;padding:8px 12px 0;scrollbar-width:none}
 .chips button{flex:0 0 auto;font-size:13px;padding:6px 12px;border-radius:999px;
      border:1px solid #cbd5e1;background:#fff;color:#1f2937}
 form{display:flex;gap:8px;padding:10px 12px calc(10px + env(safe-area-inset-bottom));
      background:#fff;border-top:1px solid #e5e7eb}
 input[type=text]{flex:1;padding:11px 14px;border:1px solid #cbd5e1;border-radius:22px;font-size:16px}
 form button{padding:0 18px;border:0;border-radius:22px;background:#2563eb;color:#fff;font-size:16px}
 .hint{font-size:12px;color:#6b7280;padding:0 14px 10px;background:#fff}
</style></head><body>
<header><b>Почтовый агент</b><a href="/view">Список писем</a></header>
<div id="log"></div>
<div class="chips">
 <button data-c="/in">Входящие</button>
 <button data-c="/out">Исходящие</button>
 <button data-c="/status">Статус</button>
 <button data-c="/log">Журнал</button>
 <button data-c="/help">Команды</button>
</div>
<form id="f"><input id="q" type="text" autocomplete="off" autocapitalize="none"
 placeholder="команда или /find счёт"><button id="s">→</button></form>
<div class="hint">/send INBOX:101 — переслать на личную почту, затем /confirm КОД</div>
<script>
const log=document.getElementById('log'),input=document.getElementById('q');
let token=localStorage.getItem('mma_token')||'';
function add(text,who){const d=document.createElement('div');d.className=who;
  d.textContent=text;log.appendChild(d);log.scrollTop=log.scrollHeight;return d;}
async function send(text){
  if(!text.trim())return;
  if(!token){token=prompt('Токен доступа (MAIL_TOKEN):')||'';if(!token)return;
    localStorage.setItem('mma_token',token);}
  add(text,'me');input.value='';
  const pending=add('…','bot');
  try{
    const r=await fetch('/api/command',{method:'POST',
      headers:{'Content-Type':'application/json','X-Auth-Token':token},
      body:JSON.stringify({text})});
    if(r.status===401){localStorage.removeItem('mma_token');token='';
      pending.className='bot err';pending.textContent='Неверный токен. Обновите страницу.';return;}
    const data=await r.json();
    pending.className='bot';pending.textContent=data.reply||'(пусто)';
  }catch(e){pending.className='bot err';pending.textContent='Нет связи: '+e;}
}
document.getElementById('f').addEventListener('submit',e=>{e.preventDefault();send(input.value);});
document.querySelectorAll('.chips button').forEach(b=>b.addEventListener('click',()=>send(b.dataset.c)));
add('Готов. /in — входящие, /find текст — поиск, /help — все команды.','bot');
if('serviceWorker' in navigator){navigator.serviceWorker.register('/sw.js').catch(()=>{});}
</script></body></html>"""

VIEW_PAGE = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Почта — просмотрщик</title>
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
</style></head><body>
<header><h1>Почта — просмотрщик</h1>
<nav><a href="/view?folder={folder}">Обновить</a><a href="/view?folder={sent}">Исходящие</a>
<a href="/">Чат с агентом</a></nav>
<form method="get" action="/view"><input type="hidden" name="folder" value="{folder}">
<input type="search" name="q" value="{q}" placeholder="поиск по теме, отправителю, телу">
<button>Найти</button></form></header>
<main>{content}</main></body></html>"""

LOGIN_PAGE = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Вход</title>
<style>body{font:16px system-ui;display:flex;align-items:center;justify-content:center;
height:100dvh;margin:0;background:#f3f4f6}form{background:#fff;padding:24px;border-radius:12px;
box-shadow:0 2px 12px #0001;display:flex;flex-direction:column;gap:12px;width:min(360px,90vw)}
input{padding:11px;border:1px solid #cbd5e1;border-radius:8px;font-size:16px}
button{padding:11px;border:0;border-radius:8px;background:#2563eb;color:#fff;font-size:16px}
p{margin:0;color:#b91c1c;font-size:14px}</style></head>
<body><form method="get" action="/">
<p>{error}</p><b>Токен доступа</b>
<input type="password" name="t" autofocus placeholder="MAIL_TOKEN">
<button>Войти</button></form></body></html>"""

MANIFEST = {
    "name": "Почтовый агент",
    "short_name": "Почта",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#f3f4f6",
    "theme_color": "#1f2937",
    "lang": "ru",
    "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"}],
}

ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 192 192">
<rect width="192" height="192" rx="34" fill="#1f2937"/>
<path d="M36 64h120v72H36z" fill="none" stroke="#e5e7eb" stroke-width="9" stroke-linejoin="round"/>
<path d="M36 68l60 44 60-44" fill="none" stroke="#93c5fd" stroke-width="9" stroke-linejoin="round"/>
</svg>"""

SW_JS = """const CACHE='mma-v1';
self.addEventListener('install',e=>{self.skipWaiting()});
self.addEventListener('activate',e=>{e.waitUntil(self.clients.claim())});
self.addEventListener('fetch',e=>{
  if(e.request.method!=='GET')return;
  e.respondWith(fetch(e.request).catch(()=>caches.match(e.request)));
});"""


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
    return (VIEW_PAGE.replace("{sent}", html.escape(sent))
            .replace("{folder}", html.escape(folder))
            .replace("{q}", html.escape(query))
            .replace("{content}", content))


def _token_from(handler, params: dict) -> str:
    token = (params.get("t") or [""])[0].strip()
    if token:
        return token
    token = handler.headers.get("X-Auth-Token", "").strip()
    if token:
        return token
    cookie = handler.headers.get("Cookie", "")
    match = re.search(r"(?:^|;\s*)mma_token=([^;]+)", cookie)
    return urllib.parse.unquote(match.group(1)) if match else ""


def make_handler(app: App, token: str = ""):
    """Один HTTP-сервер: PWA-чат, просмотрщик и API команд.

    Пустой token означает «без авторизации» — так можно только на localhost
    для отладки; --web требует MAIL_TOKEN.
    """
    class Handler(BaseHTTPRequestHandler):
        server_version = "mail-agent"

        def _send(self, status: int, body: str, ctype: str = "text/html; charset=utf-8",
                  extra: dict | None = None) -> None:
            payload = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("X-Content-Type-Options", "nosniff")
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(payload)

        def _authorized(self, params: dict) -> bool:
            if not token:
                return True
            return secrets.compare_digest(_token_from(self, params), token)

        def do_GET(self):  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            params = urllib.parse.parse_qs(parsed.query)
            path = parsed.path.rstrip("/") or "/"

            if path == "/healthz":
                self._send(200, "ok", "text/plain; charset=utf-8")
                return
            if path == "/manifest.webmanifest":
                self._send(200, json.dumps(MANIFEST, ensure_ascii=False), "application/manifest+json")
                return
            if path == "/sw.js":
                self._send(200, SW_JS, "application/javascript; charset=utf-8")
                return
            if path == "/icon.svg":
                self._send(200, ICON_SVG, "image/svg+xml")
                return

            if not self._authorized(params):
                app.audit("web_denied", path=path, ip=self.client_address[0])
                error = "Неверный токен" if (params.get("t") or [""])[0] else ""
                self._send(401, LOGIN_PAGE.replace("{error}", error),
                           extra={"WWW-Authenticate": "Cookie"})
                return

            extra = {}
            if (params.get("t") or [""])[0]:
                extra["Set-Cookie"] = (
                    f"mma_token={urllib.parse.quote(token)}; Path=/; HttpOnly; SameSite=Lax")

            if path == "/view":
                folder = (params.get("folder") or [app.cfg.inbox])[0]
                query = (params.get("q") or [""])[0].strip()
                if folder not in {app.cfg.inbox, app.cfg.sent}:
                    folder = app.cfg.inbox
                try:
                    messages = (app.store.search(query, folder, 50) if query
                                else app.store.recent(folder, 50))
                    self._send(200, render_list(messages, folder, query, app.cfg.sent), extra=extra)
                except Exception as exc:  # noqa: BLE001
                    self._send(500, f"<p>Ошибка чтения почты: {html.escape(str(exc))}</p>",
                               extra=extra)
                return

            if path == "/":
                self._send(200, CHAT_PAGE, extra=extra)
                return

            self._send(404, "<p>Не найдено.</p>")

        def do_POST(self):  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            params = urllib.parse.parse_qs(parsed.query)
            if parsed.path.rstrip("/") != "/api/command":
                self._send(404, "<p>Не найдено.</p>")
                return
            if not self._authorized(params):
                app.audit("web_denied", path="/api/command", ip=self.client_address[0])
                self._send(401, json.dumps({"reply": "Неверный токен"}, ensure_ascii=False),
                           "application/json; charset=utf-8")
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                payload = json.loads(self.rfile.read(length) or b"{}")
                text = str(payload.get("text", ""))
            except (ValueError, json.JSONDecodeError):
                self._send(400, json.dumps({"reply": "Некорректный запрос"}, ensure_ascii=False),
                           "application/json; charset=utf-8")
                return
            reply = app.handle(0, text)   # 0 = «свой интерфейс», проверка чатов не нужна
            app.audit("web_command", text=text[:200], ip=self.client_address[0])
            self._send(200, json.dumps({"reply": reply}, ensure_ascii=False),
                       "application/json; charset=utf-8")

        def log_message(self, *args):
            pass

    return Handler


def run_server(app: App, token: str = "") -> None:
    server = ThreadingHTTPServer((app.cfg.serve_host, app.cfg.serve_port),
                                 make_handler(app, token))
    base = f"http://{app.cfg.serve_host}:{app.cfg.serve_port}"
    print(f"Веб-интерфейс: {base}   (Ctrl+C — стоп)", flush=True)
    print("С телефона: либо адрес ПК в Tailscale, либо `tailscale serve` для HTTPS.",
          flush=True)
    if not token:
        print("ВНИМАНИЕ: MAIL_TOKEN не задан — сервер без пароля.", file=sys.stderr)
    if app.cfg.serve_host not in {"127.0.0.1", "localhost"}:
        print("ВНИМАНИЕ: сервер слушает не localhost. Только внутри VPN.", file=sys.stderr)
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
    parser = argparse.ArgumentParser(
        description="Почтовый агент: IMAP + свой веб-интерфейс (PWA) + опционально Telegram")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--scan", action="store_true", help="напечатать последние письма в консоль")
    group.add_argument("--web", "--serve", dest="web", action="store_true",
                       help="веб-интерфейс: чат-агент для телефона + просмотрщик почты")
    group.add_argument("--bot", action="store_true", help="запустить Telegram-бота")
    group.add_argument("--max", dest="max_bot", action="store_true",
                       help="запустить бота в мессенджере MAX")
    group.add_argument("--demo-command", metavar="TEXT", help="выполнить команду локально (отладка)")
    parser.add_argument("--folder", default=None, help="папка для --scan")
    parser.add_argument("--port", type=int, default=None, help="порт веб-интерфейса")
    parser.add_argument("--token", default=None, help="токен доступа (иначе из MAIL_TOKEN)")
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass

    cfg = Config.load()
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

    if args.max_bot:
        if not cfg.max_token:
            print("Не задан MAX_TOKEN (см. docs/no-telegram-phone-access.md).", file=sys.stderr)
            return 2
        if not cfg.allowed_chat_ids:
            print("Не задан ALLOWED_CHAT_IDS — бот не должен отвечать всем подряд.",
                  file=sys.stderr)
            return 2
        build_app(cfg, telegram=Max(cfg.max_token)).run_bot()
        return 0

    app = build_app(cfg)
    if args.web:
        token = args.token or cfg.web_token
        if not token:
            print("Задайте MAIL_TOKEN (или --token): без него интерфейс открыт всем.",
                  file=sys.stderr)
            return 2
        run_server(app, token)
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
