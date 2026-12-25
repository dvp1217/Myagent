#!/usr/bin/env python3
"""imap_probe.py — проверка: открыт ли IMAP у рабочей почты и пускает ли он меня.

Отвечает на три вопроса за один запуск:
  1. кто вообще обслуживает домен (по MX-записи);
  2. открыт ли IMAP-порт (993/143) на кандидатах вроде imap.<домен>;
  3. пускает ли сервер с моими учётными данными — и если нет, то почему
     (неверный пароль / нужен пароль приложения / требуется OAuth2).

Примеры:
  python scripts/imap_probe.py --email ivanov@company.ru
  python scripts/imap_probe.py --email ivanov@company.ru --password "пароль-приложения"
  python scripts/imap_probe.py --email ivanov@company.ru --host mail.company.ru --json

Ничего не отправляет и не меняет: только CONNECT / LOGIN / LIST / EXAMINE.
"""

from __future__ import annotations

import argparse
import getpass
import imaplib
import json
import re
import socket
import ssl
import subprocess
import sys
from dataclasses import dataclass, field

# Известные провайдеры: домен -> (IMAP-хост, порт, подсказка)
KNOWN = {
    "mail.ru": ("imap.mail.ru", 993, "нужен «пароль для внешнего приложения»"),
    "inbox.ru": ("imap.mail.ru", 993, "нужен пароль для внешнего приложения"),
    "list.ru": ("imap.mail.ru", 993, "нужен пароль для внешнего приложения"),
    "bk.ru": ("imap.mail.ru", 993, "нужен пароль для внешнего приложения"),
    "internet.ru": ("imap.mail.ru", 993, "нужен пароль для внешнего приложения"),
    "yandex.ru": ("imap.yandex.ru", 993, "нужен пароль приложений + включить IMAP в настройках"),
    "ya.ru": ("imap.yandex.ru", 993, "нужен пароль приложений + включить IMAP"),
    "yandex.by": ("imap.yandex.ru", 993, "нужен пароль приложений"),
    "yandex.kz": ("imap.yandex.ru", 993, "нужен пароль приложений"),
    "gmail.com": ("imap.gmail.com", 993, "нужен App password при включённой 2FA"),
    "googlemail.com": ("imap.gmail.com", 993, "нужен App password"),
    "outlook.com": ("outlook.office365.com", 993, "M365: IMAP часто закрыт администратором"),
    "hotmail.com": ("outlook.office365.com", 993, "M365: IMAP часто закрыт"),
    "live.com": ("outlook.office365.com", 993, "M365: IMAP часто закрыт"),
    "rambler.ru": ("imap.rambler.ru", 993, "пароль приложения"),
    "vk.com": ("imap.mail.ru", 993, "почта VK -> imap.mail.ru"),
}

OAUTH_HINTS = ("LOGINDISABLED", "PRIVACYREQUIRED", "AUTH=OAUTHBEARER", "AUTH=XOAUTH2")


@dataclass
class ProbeResult:
    host: str
    port: int
    reachable: bool = False
    login_ok: bool | None = None
    capabilities: list[str] = field(default_factory=list)
    folders: list[str] = field(default_factory=list)
    inbox_total: int | None = None
    error: str = ""
    verdict: str = ""


# ---------------------------------------------------------------------------
# Сеть
# ---------------------------------------------------------------------------
def mx_records(domain: str) -> list[str]:
    """MX-запись подсказывает, кто обслуживает почту (Exchange, Яндекс, Mail.ru...)."""
    try:
        proc = subprocess.run(["nslookup", "-type=MX", domain],
                              capture_output=True, text=True, timeout=15)
        out = proc.stdout + proc.stderr
    except (OSError, subprocess.SubprocessError):
        return []
    hosts = re.findall(r"mail exchanger = \d+\s+(\S+)", out)
    if not hosts:
        hosts = re.findall(r"MX preference = \d+, mail exchanger = (\S+)", out)
    return [h.rstrip(".") for h in hosts]


def tcp_open(host: str, port: int, timeout: float = 6.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def candidates(email: str, explicit_host: str | None) -> list[tuple[str, int, str]]:
    domain = email.rsplit("@", 1)[-1].lower()
    found: list[tuple[str, int, str]] = []
    if explicit_host:
        found.append((explicit_host, 993, "указан вручную"))
    if domain in KNOWN:
        host, port, hint = KNOWN[domain]
        found.append((host, port, hint))
    found.append((f"imap.{domain}", 993, "стандартное имя"))
    found.append((f"mail.{domain}", 993, "альтернативное имя"))
    # дедупликация с сохранением порядка
    seen: set[tuple[str, int]] = set()
    unique = []
    for host, port, hint in found:
        if (host, port) in seen:
            continue
        seen.add((host, port))
        unique.append((host, port, hint))
    return unique


# ---------------------------------------------------------------------------
# Проба IMAP
# ---------------------------------------------------------------------------
def probe(host: str, port: int, user: str = "", password: str = "",
          use_tls: bool = True, timeout: float = 10.0) -> ProbeResult:
    result = ProbeResult(host=host, port=port)
    result.reachable = tcp_open(host, port, timeout)
    if not result.reachable:
        result.verdict = "порт закрыт или хост недоступен"
        return result

    client = None
    try:
        context = ssl.create_default_context()
        client = (imaplib.IMAP4_SSL(host, port, timeout=timeout, ssl_context=context)
                  if use_tls else imaplib.IMAP4(host, port, timeout=timeout))
        result.capabilities = sorted(getattr(client, "capabilities", ()))

        oauth_only = any(hint in " ".join(result.capabilities) for hint in OAUTH_HINTS)
        if not (user and password):
            result.verdict = ("порт открыт; учётные данные не передавались — "
                              "для проверки входа добавьте --password")
            if oauth_only:
                result.verdict += " (сервер заявляет только OAuth)"
            return result

        try:
            client.login(user, password)
            result.login_ok = True
        except imaplib.IMAP4.error as exc:
            result.login_ok = False
            result.error = str(exc)
            lowered = result.error.lower()
            if oauth_only or "privacyrequired" in lowered or "logindisabled" in lowered:
                result.verdict = ("вход по паролю запрещён: сервер требует OAuth2 / современную "
                                  "аутентификацию (пароль приложения не поможет)")
            elif "authenticationfailed" in lowered or "invalid" in lowered:
                result.verdict = ("логин отклонён: либо неверный пароль, либо IMAP выключен для "
                                  "ящика, либо нужен пароль приложения")
            else:
                result.verdict = f"логин отклонён: {result.error[:160]}"
            return result

        status, data = client.list()
        if status == "OK":
            for item in data or []:
                text = item.decode(errors="replace") if isinstance(item, bytes) else str(item)
                match = re.search(r'"([^"]+)"\s*$', text)
                if match:
                    result.folders.append(match.group(1))

        status, data = client.select("INBOX", readonly=True)
        if status == "OK" and data and data[0]:
            try:
                result.inbox_total = int(data[0])
            except (TypeError, ValueError):
                result.inbox_total = None

        result.verdict = "IMAP работает, вход выполнен — агент можно настраивать"
        return result
    except (imaplib.IMAP4.error, ssl.SSLError, OSError) as exc:
        result.error = str(exc)
        result.verdict = f"порт открыт, но соединение не удалось: {exc}"
        return result
    finally:
        if client is not None:
            try:
                client.logout()
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------------------
# Вывод
# ---------------------------------------------------------------------------
def print_report(email: str, mx: list[str], results: list[ProbeResult]) -> None:
    print(f"Ящик: {email}")
    if mx:
        print("MX-записи домена (кто обслуживает почту):")
        for host in mx:
            provider = ""
            if "outlook" in host or "protection" in host:
                provider = "  <- Microsoft 365 / Exchange Online"
            elif "yandex" in host:
                provider = "  <- Яндекс"
            elif "mail.ru" in host:
                provider = "  <- Mail.ru / VK"
            elif "google" in host:
                provider = "  <- Google Workspace"
            print(f"  · {host}{provider}")
        if any("outlook" in h or "protection" in h for h in mx):
            print("  M365: внешний IMAP обычно выключен администратором. "
                  "Варианты: попросить ИТ включить, OAuth2, или адаптер через Outlook COM.")
    else:
        print("MX-записи получить не удалось (нет nslookup или домен внутренний).")

    print("\nПроверка кандидатов:")
    for res in results:
        mark = "✓" if res.login_ok else ("·" if res.reachable else "✗")
        print(f"  {mark} {res.host}:{res.port} — {res.verdict}")
        if res.folders:
            print(f"    папок: {len(res.folders)} ({', '.join(res.folders[:6])}"
                  f"{'…' if len(res.folders) > 6 else ''})")
        if res.inbox_total is not None:
            print(f"    писем в INBOX: {res.inbox_total}")

    working = [r for r in results if r.login_ok]
    open_without_login = [r for r in results if r.reachable and r.login_ok is None]
    print()
    if working:
        best = working[0]
        print(f"ИТОГ: используйте IMAP_HOST={best.host} IMAP_PORT={best.port}")
        print(f"      папка исходящих — уточните в списке выше (обычно Sent или Отправленные)")
    elif open_without_login:
        print("ИТОГ: порт открыт, но вход не проверялся. Повторите с --password.")
    elif any(r.reachable for r in results):
        print("ИТОГ: порты открыты, но вход не удался. Смотрите причины выше:")
        print("      пароль приложения / включить IMAP в настройках ящика / OAuth2.")
    else:
        print("ИТОГ: ни один IMAP-порт не открыт.")
        print("      Скорее всего IMAP выключен администратором (типично для корпоративного")
        print("      Exchange/M365), либо доступен только внутри корпоративной сети/VPN.")
        print("      Что делать: спросить ИТ про IMAP/SMTP; либо использовать адаптер через")
        print("      Outlook COM (см. docs/email-agent.md); либо правила авто-пересылки на")
        print("      стороне почтового сервера.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Проверка доступности IMAP для ящика")
    parser.add_argument("--email", required=True, help="адрес почты")
    parser.add_argument("--password", default=None, help="пароль (иначе спросим или из MAIL_PASSWORD)")
    parser.add_argument("--host", default=None, help="проверить конкретный хост")
    parser.add_argument("--port", type=int, default=None, help="порт (по умолчанию 993)")
    parser.add_argument("--no-tls", action="store_true", help="без шифрования (порт 143, отладка)")
    parser.add_argument("--json", action="store_true", help="машиночитаемый вывод")
    parser.add_argument("--timeout", type=float, default=8.0, help="таймаут, сек")
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass

    password = args.password
    if password is None:
        import os
        password = os.environ.get("MAIL_PASSWORD", "")
    if not password and not args.json:
        try:
            password = getpass.getpass("Пароль (можно пропустить Enter): ")
        except (EOFError, OSError):
            password = ""

    user = args.email
    mx = mx_records(user.rsplit("@", 1)[-1])

    if args.host:
        plan = [(args.host, args.port or (143 if args.no_tls else 993), "указан вручную")]
    else:
        plan = candidates(user, None)

    results: list[ProbeResult] = []
    for host, port, _hint in plan:
        res = probe(host, port, user, password, use_tls=not args.no_tls, timeout=args.timeout)
        results.append(res)
        if args.port and args.host:
            break

    if args.json:
        print(json.dumps({
            "email": user,
            "mx": mx,
            "results": [{
                "host": r.host, "port": r.port, "reachable": r.reachable,
                "login_ok": r.login_ok, "capabilities": r.capabilities,
                "folders": r.folders, "inbox_total": r.inbox_total,
                "error": r.error, "verdict": r.verdict,
            } for r in results],
        }, ensure_ascii=False, indent=2))
        return 0

    print_report(user, mx, results)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
