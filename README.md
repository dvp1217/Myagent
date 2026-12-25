# Myagent

Локальный AI-агент на домашнем ПК: план сборки, стартовая конфигурация и рабочие скрипты.

**Железо:** i5-13400 · 32 ГБ RAM · RTX 4060 8 ГБ · SSD 500 ГБ · **Windows 10**
**Профиль:** рутина по расписанию + гибрид с облаком на сложных шагах.

## С чего начать

1. **[docs/setup-windows10.md](docs/setup-windows10.md)** — окружение под Windows 10 (Docker vs npm, n8n, Open WebUI, автозапуск).
2. **[docs/routine-folder-digest.md](docs/routine-folder-digest.md)** — первый рабочий сценарий: папка → разбор моделью → отчёт в Markdown/CSV.
3. **[PLAN.md](PLAN.md)** — стратегия: оценка железа, выбор моделей, безопасность, план на 2–3 недели.

## Быстрый старт (рутина, без Docker)

```powershell
py -3.11 -m venv C:\agent\venv
C:\agent\venv\Scripts\pip install -r .\scripts\requirements.txt

# проверка на своих файлах, ничего не меняя на диске
C:\agent\venv\Scripts\python.exe .\scripts\folder_digest.py `
  --inbox C:\agent\inbox --report C:\agent\reports\digest --dry-run
```

Смоук-тест (не требует ни GPU, ни Ollama — поднимает фейковый сервер):

```powershell
python tests\test_folder_digest.py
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
