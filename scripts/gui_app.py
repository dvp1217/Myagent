#!/usr/bin/env python3
"""gui_app.py — окно приложения на Tkinter (используется из desktop_app.py).

Отдельный модуль нужен, чтобы самопроверка (--check) и серверная часть
работали на машинах без tkinter.
"""

from __future__ import annotations

import re
import sys
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mail_agent as ma  # noqa: E402

APP_TITLE = "Почтовый агент"
BG = "#f4f5f7"

class SettingsDialog(tk.Toplevel):
    """Форма настроек: всё, что раньше приходилось писать через setx."""

    FIELDS = [
        ("IMAP-сервер", "imap_host"),
        ("IMAP-порт", "imap_port"),
        ("SMTP-сервер", "smtp_host"),
        ("SMTP-порт", "smtp_port"),
        ("Логин (адрес почты)", "user"),
        ("Пароль приложения", "password"),
        ("Папка входящих", "inbox"),
        ("Папка исходящих", "sent"),
        ("Пересылать на адрес", "forward_to"),
        ("Токен для веб-версии", "web_token"),
    ]

    def __init__(self, parent: "MailAgentApp"):
        super().__init__(parent.root)
        self.parent = parent
        self.title("Настройки")
        self.resizable(False, False)
        self.transient(parent.root)
        self.grab_set()

        cfg = parent.cfg
        self.entries: dict[str, tk.Entry] = {}
        frame = ttk.Frame(self, padding=14)
        frame.pack(fill="both", expand=True)

        rows = [
            ("IMAP-сервер", cfg.imap_host),
            ("IMAP-порт", str(cfg.imap_port)),
            ("SMTP-сервер", cfg.smtp_host),
            ("SMTP-порт", str(cfg.smtp_port)),
            ("Логин (адрес почты)", cfg.user),
            ("Пароль приложения", cfg.password),
            ("Папка входящих", cfg.inbox),
            ("Папка исходящих", cfg.sent),
            ("Пересылать на адрес", ", ".join(cfg.allowed_forward_to)),
            ("Токен для веб-версии", cfg.web_token),
        ]
        for row, (label, value) in enumerate(rows):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", pady=3, padx=(0, 10))
            entry = ttk.Entry(frame, width=34, show="*" if label.startswith("Пароль") else "")
            entry.insert(0, value)
            entry.grid(row=row, column=1, sticky="we", pady=3)
            self.entries[label] = entry

        ttk.Label(
            frame,
            text=("Пароль хранится в файле настроек в вашем профиле Windows.\n"
                  "Используйте пароль приложения для почты, а не основной пароль.\n"
                  "Файл: " + str(ma.Config.default_path())),
            foreground="#555", justify="left",
        ).grid(row=len(rows), column=0, columnspan=2, pady=(10, 0), sticky="w")

        buttons = ttk.Frame(frame)
        buttons.grid(row=len(rows) + 1, column=0, columnspan=2, pady=(12, 0), sticky="e")
        ttk.Button(buttons, text="Отмена", command=self.destroy).pack(side="right", padx=(8, 0))
        ttk.Button(buttons, text="Сохранить", command=self.save).pack(side="right")
        ttk.Button(buttons, text="Проверить связь",
                   command=self.test_connection).pack(side="left")

    def _value(self, label: str) -> str:
        return self.entries[label].get().strip()

    def collect(self) -> ma.Config:
        """Собрать настройки из полей формы (без сохранения на диск)."""
        cfg = ma.Config(**{k: v for k, v in self.parent.cfg.__dict__.items()})
        cfg.imap_host = ma.normalize_host(self._value("IMAP-сервер"))
        cfg.smtp_host = ma.normalize_host(self._value("SMTP-сервер"))
        cfg.user = self._value("Логин (адрес почты)")
        cfg.password = self._value("Пароль приложения")
        cfg.inbox = self._value("Папка входящих") or "INBOX"
        cfg.sent = self._value("Папка исходящих") or "Sent"
        cfg.web_token = self._value("Токен для веб-версии")
        for label, attr in (("IMAP-порт", "imap_port"), ("SMTP-порт", "smtp_port")):
            try:
                value = int(self._value(label) or 0)
                if value:
                    setattr(cfg, attr, value)
            except ValueError:
                pass
        targets = [a.strip().lower() for a in
                   self._value("Пересылать на адрес").replace(";", ",").split(",") if a.strip()]
        cfg.allowed_forward_to = targets
        cfg.mode = "imap" if (cfg.imap_host and cfg.user and cfg.password) else "demo"
        return cfg

    def test_connection(self) -> None:
        """Проверить DNS, порты и вход прямо из формы — до сохранения."""
        cfg = self.collect()
        self.configure(cursor="watch")
        self.update_idletasks()
        try:
            report = ma.diagnose_connection(cfg)
        except Exception as exc:  # noqa: BLE001
            report = "Ошибка проверки: " + str(exc)
        finally:
            self.configure(cursor="")
        messagebox.showinfo("Проверка подключения", report)

    def save(self) -> None:
        cfg = self.parent.cfg
        cfg.imap_host = ma.normalize_host(self._value("IMAP-сервер"))
        cfg.smtp_host = ma.normalize_host(self._value("SMTP-сервер"))
        cfg.user = self._value("Логин (адрес почты)")
        cfg.password = self._value("Пароль приложения")
        cfg.inbox = self._value("Папка входящих") or "INBOX"
        cfg.sent = self._value("Папка исходящих") or "Sent"
        cfg.web_token = self._value("Токен для веб-версии")
        for label, attr in (("IMAP-порт", "imap_port"), ("SMTP-порт", "smtp_port")):
            try:
                setattr(cfg, attr, int(self._value(label) or 0) or getattr(cfg, attr))
            except ValueError:
                pass
        targets = [a.strip().lower() for a in self._value("Пересылать на адрес").split(",") if a.strip()]
        cfg.allowed_forward_to = targets
        cfg.mode = "imap" if (cfg.imap_host and cfg.user and cfg.password) else "demo"
        try:
            path = cfg.save()
        except OSError as exc:
            messagebox.showerror(APP_TITLE, f"Не удалось сохранить настройки:\n{exc}")
            return
        self.destroy()
        self.parent.rebuild()
        self.parent.write(f"Настройки сохранены: {path}")
        if cfg.mode == "demo":
            self.parent.write("Пока не заполнены IMAP-сервер, логин и пароль — работаю в демо-режиме.")


class MailAgentApp:
    def __init__(self, root: tk.Tk, cfg: ma.Config):
        self.root = root
        self.cfg = cfg
        self.app: ma.App | None = None
        self.current: list[ma.Message] = []

        root.title(f"{APP_TITLE} — {cfg.user or 'демо-режим'}")
        root.geometry("1000x640")
        root.minsize(720, 460)
        root.configure(bg=BG)
        self._build_widgets()
        self.rebuild()

    # ---------------------------------------------------------------- вид
    def _build_widgets(self) -> None:
        toolbar = ttk.Frame(self.root, padding=(10, 8))
        toolbar.pack(fill="x")
        for text, action in (
            ("Входящие", lambda: self.run("/in")),
            ("Исходящие", lambda: self.run("/out")),
            ("Статус", lambda: self.run("/status")),
            ("Журнал", lambda: self.run("/log")),
            ("Переслать выбранное", self.forward_selected),
            ("Обновить", self.refresh_list),
            ("Проверить связь", self.check_connection),
            ("Настройки", self.open_settings),
        ):
            ttk.Button(toolbar, text=text, command=action).pack(side="left", padx=3)

        self.search_var = tk.StringVar()
        search = ttk.Frame(self.root, padding=(10, 0, 10, 8))
        search.pack(fill="x")
        ttk.Label(search, text="Поиск:").pack(side="left")
        ttk.Entry(search, textvariable=self.search_var).pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(search, text="Найти", command=self.do_search).pack(side="left")

        body = ttk.Panedwindow(self.root, orient="horizontal")
        body.pack(fill="both", expand=True, padx=10, pady=(0, 6))

        left = ttk.Frame(body)
        self.listbox = tk.Listbox(left, activestyle="none", font=("Segoe UI", 10))
        scroll = ttk.Scrollbar(left, orient="vertical", command=self.listbox.yview)
        self.listbox.configure(yscrollcommand=scroll.set)
        self.listbox.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.listbox.bind("<Double-Button-1>", lambda _e: self.show_selected())
        body.add(left, weight=3)

        right = ttk.Frame(body)
        self.output = tk.Text(right, wrap="word", font=("Segoe UI", 10), padx=10, pady=8,
                              bg="white", relief="flat")
        out_scroll = ttk.Scrollbar(right, orient="vertical", command=self.output.yview)
        self.output.configure(yscrollcommand=out_scroll.set, state="disabled")
        self.output.pack(side="left", fill="both", expand=True)
        out_scroll.pack(side="right", fill="y")
        body.add(right, weight=4)

        bottom = ttk.Frame(self.root, padding=(10, 0, 10, 10))
        bottom.pack(fill="x")
        self.command_var = tk.StringVar()
        entry = ttk.Entry(bottom, textvariable=self.command_var, font=("Segoe UI", 10))
        entry.pack(side="left", fill="x", expand=True)
        entry.bind("<Return>", lambda _e: self.run(self.command_var.get(), clear=True))
        ttk.Button(bottom, text="Выполнить",
                   command=lambda: self.run(self.command_var.get(), clear=True)).pack(side="left", padx=6)

        self.status = ttk.Label(self.root, anchor="w", padding=(12, 4), foreground="#333")
        self.status.pack(fill="x")

    # ------------------------------------------------------------ логика
    def rebuild(self) -> None:
        """Пересоздать App после смены настроек (например, подключили IMAP)."""
        try:
            self.app = ma.build_app(self.cfg, telegram=ma.FakeTelegram())
        except Exception as exc:  # noqa: BLE001
            self.app = None
            self.write(f"Не удалось создать агента: {exc}")
            return
        mode = "демо-режим (без почты)" if self.cfg.mode == "demo" else "IMAP " + (self.cfg.imap_host or "")
        self.root.title(f"{APP_TITLE} — {self.cfg.user or 'демо-режим'}")
        self.status.configure(text=f"{mode}  ·  ящик: {self.cfg.user or '—'}  ·  "
                                   f"пересылка на: {', '.join(self.cfg.allowed_forward_to) or 'не настроена'}")
        self.write("Текущие настройки: IMAP " + (self.cfg.imap_host or "—") +
                   ":" + str(self.cfg.imap_port) +
                   ", SMTP " + (self.cfg.smtp_host or "—") + ":" + str(self.cfg.smtp_port) +
                   ", логин " + (self.cfg.user or "—") +
                   ", пароль " + ("задан" if self.cfg.password else "НЕ задан") +
                   ", папки " + self.cfg.inbox + "/" + self.cfg.sent)
        self.refresh_list()

    def check_connection(self) -> None:
        """Кнопка «Проверить связь»: понятный отчёт вместо голой ошибки Python."""
        self.busy(True)
        try:
            report = ma.diagnose_connection(self.cfg)
        except Exception as exc:  # noqa: BLE001
            report = "Ошибка проверки: " + str(exc)
        finally:
            self.busy(False)
        self.write("=== Проверка подключения ===\n" + report)
        messagebox.showinfo(APP_TITLE, report)

    def write(self, text: str) -> None:
        self.output.configure(state="normal")
        self.output.insert("end", text.rstrip() + "\n\n")
        self.output.see("end")
        self.output.configure(state="disabled")

    def busy(self, flag: bool) -> None:
        self.root.configure(cursor="watch" if flag else "")
        self.root.update_idletasks()

    def run(self, command: str, clear: bool = False) -> None:
        command = (command or "").strip()
        if not command or self.app is None:
            return
        if clear:
            self.command_var.set("")
        self.busy(True)
        try:
            self.write(f"> {command}\n{self.app.handle(0, command)}")
        except Exception as exc:  # noqa: BLE001
            self.write(f"> {command}\nОшибка: {exc}")
        finally:
            self.busy(False)

    def refresh_list(self, messages: list[ma.Message] | None = None, folder: str | None = None) -> None:
        if self.app is None:
            return
        folder = folder or self.cfg.inbox
        self.busy(True)
        try:
            self.current = messages if messages is not None else list(self.app.store.recent(folder, 50))
        except Exception as exc:  # noqa: BLE001
            self.current = []
            self.write(f"Не удалось прочитать папку {folder}: {exc}")
        finally:
            self.busy(False)
        self.listbox.delete(0, "end")
        for msg in self.current:
            self.listbox.insert("end", f"{msg.date_str()}  {msg.subject[:60]}  — {msg.from_[:28]}")

    def do_search(self) -> None:
        needle = self.search_var.get().strip()
        if self.app is None or not needle:
            self.refresh_list()
            return
        self.busy(True)
        try:
            found = (list(self.app.store.search(needle, self.cfg.inbox, 50))
                     + list(self.app.store.search(needle, self.cfg.sent, 50)))
        except Exception as exc:  # noqa: BLE001
            found = []
            self.write(f"Ошибка поиска: {exc}")
        finally:
            self.busy(False)
        self.refresh_list(found)
        self.write(f"Поиск «{needle}»: найдено {len(found)}")

    def _selected(self) -> ma.Message | None:
        selection = self.listbox.curselection()
        if not selection:
            messagebox.showinfo(APP_TITLE, "Сначала выберите письмо в списке.")
            return None
        index = int(selection[0])
        return self.current[index] if 0 <= index < len(self.current) else None

    def show_selected(self) -> None:
        msg = self._selected()
        if msg is not None:
            self.run(f"/show {msg.key}")

    def forward_selected(self) -> None:
        msg = self._selected()
        if msg is None or self.app is None:
            return
        if not self.cfg.allowed_forward_to:
            messagebox.showwarning(APP_TITLE, "В настройках не указан адрес для пересылки.")
            return
        target = self.cfg.allowed_forward_to[0]
        if not messagebox.askyesno(
                APP_TITLE,
                f"Переслать письмо на {target}?\n\n{msg.subject}\nот {msg.from_}"):
            return
        self.busy(True)
        try:
            reply = self.app.handle(0, f"/send {msg.key}")
            match = re.search(r"/confirm\s+(\S+)", reply)
            if not match:
                self.write(reply)
                return
            result = self.app.handle(0, f"/confirm {match.group(1)}")
            self.write(f"> пересылка {msg.key}\n{result}")
        finally:
            self.busy(False)

    def open_settings(self) -> None:
        SettingsDialog(self)


def run_gui(demo: bool = False) -> int:
    cfg = ma.Config.load()
    if demo:
        cfg.mode = "demo"
    root = tk.Tk()
    try:
        root.iconname(APP_TITLE)
    except tk.TclError:
        pass
    MailAgentApp(root, cfg)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(run_gui("--demo" in sys.argv))
