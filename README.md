# Myagent

Локальный AI-агент на домашнем ПК: план сборки, стартовая конфигурация и рабочие скрипты.

**Железо:** i5-13400 · 32 ГБ RAM · RTX 4060 8 ГБ · SSD 500 ГБ
**ОС:** Windows 10 Pro 22H2 (19045.6456) — Docker Desktop поддерживается, RDP встроен
**Профиль:** рутина по расписанию + гибрид с облаком на сложных шагах

## Сначала — файлы на своём ПК

Скрипты из этого репозитория не появляются на компьютере сами. Пока их нет,
`python scripts\imap_probe.py` выдаст «can't open file ... No such file or directory» —
он ищет файл в текущей папке, а не в репозитории.

```powershell
# вариант 1: git (ветка с актуальным кодом)
git clone -b arena/866e8201-myagent https://github.com/dvp1217/Myagent.git C:\agent
# вариант 2: без git — GitHub -> Code -> Download ZIP -> распаковать в C:\agent

cd C:\agent
python scripts\imap_probe.py --email ivanov@company.ru
```

Проверка почвы без Python и без репозитория (одна команда в PowerShell):

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\diagnose-mail.ps1 -Email ivanov@company.ru
# или совсем без файлов:
nslookup -type=MX company.ru
Test-NetConnection imap.company.ru -Port 993
```

## С чего начать

1. **[docs/setup-windows10.md](docs/setup-windows10.md)** — окружение под Windows 10 (Docker vs npm, n8n, Open WebUI, автозапуск).
2. **[docs/routine-folder-digest.md](docs/routine-folder-digest.md)** — первый рабочий сценарий: папка → разбор моделью → отчёт в Markdown/CSV.
3. **[docs/desktop-app.md](docs/desktop-app.md)** — **MailAgent.exe**: обычная программа для Windows, без PowerShell и Python (готовый файл в [релизе](https://github.com/dvp1217/Myagent/releases/tag/exe-latest)).
4. **[docs/email-agent.md](docs/email-agent.md)** — рабочая почта: диагностика IMAP, просмотр входящих/исходящих, пересылка на личный адрес.
5. **[docs/no-telegram-phone-access.md](docs/no-telegram-phone-access.md)** — управление с телефона без Telegram: своё APK, веб-интерфейс (PWA), MAX/VK Teams, ntfy.
6. **[android/](android/)** — своё APK: готовый файл в [релизе apk-latest](https://github.com/dvp1217/Myagent/releases/tag/apk-latest), пересборка в Actions ([инструкция](android/README.md)).
7. **[docs/remote-access.md](docs/remote-access.md)** — с телефона: Техэксперт, файлы ПК, RDP через Tailscale, безопасность.
8. **[PLAN.md](PLAN.md)** — стратегия: оценка железа, выбор моделей, безопасность, план на 2–3 недели.

## Быстрый старт (рутина, без Docker)

```powershell
py -3.11 -m venv C:\agent\venv
C:\agent\venv\Scripts\pip install -r .\scripts\requirements.txt

# проверка на своих файлах, ничего не меняя на диске
C:\agent\venv\Scripts\python.exe .\scripts\folder_digest.py `
  --inbox C:\agent\inbox --report C:\agent\reports\digest --dry-run
```

Самый простой путь — скачать `MailAgent.exe` (см. [docs/desktop-app.md](docs/desktop-app.md)) и заполнить настройки в окне.

Из терминала — сначала на демо-данных, без реального ящика:

```powershell
$env:MAIL_MODE="demo"; python scripts\mail_agent.py --scan
python scripts\mail_agent.py --web --token demo123     # http://127.0.0.1:8765
```

Открыт ли IMAP у рабочей почты (домен определяется сам, подставлять ничего не надо):

```powershell
powershell -ExecutionPolicy Bypass -File C:\agent\scripts\find-mail-domain.ps1
# или, если адрес уже знаете:
python C:\agent\scripts\imap_probe.py --email ivanov@company.ru
```

Тесты (не требуют ни GPU, ни Ollama, ни почты — поднимают фейковые серверы):

```powershell
python tests\test_folder_digest.py
python tests\test_mail_agent.py
python tests\test_imap_probe.py
```

## Если Docker на вашей сборке Win10 работает

```powershell
powershell -ExecutionPolicy Bypass -File .\starter\setup-ollama.ps1
Copy-Item .\starter\.env.example .\starter\.env   # впишите WEBUI_SECRET_KEY
docker compose -f .\starter\docker-compose.yml up -d
```

Open WebUI — http://localhost:3000 · n8n — http://localhost:5678

## Принцип

1. Сначала **детерминированные сценарии** (скрипт или n8n, локальная модель внутри пайплайна) — 90% пользы.
2. Потом **свободный агент** с 3–5 инструментами через MCP.
3. Компьютер-контроль (UI-TARS) — в последнюю очередь и в песочнице.

На 8 ГБ VRAM комфортно живут модели 8–9B в Q4 (`qwen3.5:9b`), а MoE 30–35B-A3B с выгрузкой в RAM даёт «умный» режим за счёт ваших 32 ГБ системной памяти.
