# Окружение на Windows 10

Здесь только то, что отличается от «обычного» гайда под Windows 11.

> **Фактическая конфигурация (проверено):** Windows 10 **Pro**, версия **22H2**, сборка **19045.6456**.
> Это значит: Docker Desktop официально поддерживается (редакция Pro + сборка 19045) → **путь A рабочий**.
> Путь B (без Docker) остаётся резервом — на случай, если Docker обновлением сломается или Docker Desktop
> перестанет поддерживать Win10 (она вне поддержки Microsoft с октября 2025).

## 0. Сначала выясните редакцию и сборку

```powershell
winver                       # откроет окно: версия и сборка
# или
Get-ComputerInfo | Select-Object WindowsProductName, OsBuildNumber, OsVersion
```

Важно два числа: **редакция** (Home / Pro / Education / Enterprise) и **сборка** (например 19045 = 22H2).

- Windows 10 **22H2 (19045)** — последняя поддерживаемая; всё ниже современный Docker Desktop просто не установится.
- Свежие релизы Docker Desktop для Windows 10 перечисляют **Pro / Enterprise / Education**; на **Home** официальной поддержки может не быть.
- Windows 10 вне поддержки Microsoft с октября 2025 — Docker в любой момент может убрать её из требований. Это ещё один аргумент за путь без Docker.

Отсюда две ветки. Выбирайте по факту, а не по вкусу.

---

## Путь A — Docker есть и работает

Если редакция Pro/Education/Enterprise и сборка 19045:

```powershell
wsl --version                # нужен WSL 2.1.5+
docker --version
docker compose -f .\starter\docker-compose.yml up -d
```

Память WSL по умолчанию отъедает до половины RAM. Ограничьте её, чтобы Ollama и модель жили в своих 32 ГБ: создайте `C:\Users\<вы>\.wslconfig`

```ini
[wsl2]
memory=6GB
processors=4
swap=2GB
```

затем `wsl --shutdown` и заново запустите Docker Desktop.

Docker-путь даёт: Open WebUI на :3000, n8n на :5678, обновление одной командой `docker compose pull`.

## Путь B — без Docker (Win10 Home, старая сборка, не хочется WSL)

Полностью рабочий вариант, просто чуть больше ручной работы.

### B1. Ollama — как обычно

Нативно, с CUDA. Ничего специфичного для Win10.

### B2. n8n через Node.js

Нюансы на декабрь 2026:

- **n8n 3.0 существует только в Docker**, npm-пакета для неё нет. npm-установки навсегда остаются на ветке 2.x — это нормально и поддерживается.
- **n8n 2.36+ требует Node.js 24.** На Node 22 `npx n8n` молча поставит старую 2.22 — выглядит как «работает», но версия полугодовой давности.
- Node 25/26 ломают нативный модуль `isolated-vm` — не ставьте их.

```powershell
node --version               # нужен v24.x
npm install -g n8n@2
n8n start                    # http://localhost:5678
```

Автозапуск без Docker — Планировщик задач (задача «при входе в систему», триггер At log on):

```powershell
$action  = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c n8n start >> C:\agent\logs\n8n.log 2>&1"
$trigger = New-ScheduledTaskTrigger -AtLogOn
Register-ScheduledTask -TaskName "n8n" -Action $action -Trigger $trigger -RunLevel Limited
```

**Сразу сохраните два места:**
1. переменную `N8N_ENCRYPTION_KEY` (задайте вручную и запишите — без неё все сохранённые креды не восстановить);
2. папку `%USERPROFILE%\.n8n` целиком (там база SQLite и ключ).

Есть сторонние GUI-установщики n8n под Windows (неподписанные exe) — работают, но для агента с доступом к файлам я бы не тянул неподписанный установщик: ставьте npm-пакетом.

### B3. Интерфейс чата

Три варианта по возрастанию сложности:

| Вариант | Как | Когда подходит |
|---|---|---|
| **LM Studio** | обычный установщик | нужен только чат + загрузка документов; MCP-хост с 0.3.17 |
| **Open WebUI через pip** | `python -m venv C:\agent\owui && C:\agent\owui\Scripts\pip install open-webui` затем `open-webui serve` | нужен именно Open WebUI (RAG, MCP, пользователи). Требует Python 3.11; держите в отдельном venv — зависимостей много |
| **Jan** | установщик | совсем не хочется терминала, MCP поддержан |

Для рутины (n8n) интерфейс чата вообще вторичен: скрипты и воркфлоу работают без него.

### B4. Python для скриптов

```powershell
py -0p                        # какие версии есть
py -3.11 -m venv C:\agent\venv
C:\agent\venv\Scripts\pip install -r .\scripts\requirements.txt
```

---

## Общее: папки и права

```
C:\agent\
├── inbox\        ← сюда падают файлы на разбор
├── reports\      ← отчёты digest.md / digest.csv
├── scripts\      ← folder_digest.py
├── logs\
└── venv\
```

- Агент **никогда** не запускается от администратора.
- Папка `C:\agent` — единственное место, куда агенту разрешено писать. Личные документы, пароли, банк — вне её.
- Если хочется жёстче: отдельный пользователь Windows `agent` с правами только на `C:\agent`, а вы работаете под своим.
- Бэкап: `C:\agent` + `%USERPROFILE%\.n8n` + `.env` с ключами → на внешний носитель. Модели бэкапить не нужно, они скачиваются заново.

## Проверка, что всё живо

```powershell
curl http://127.0.0.1:11434/api/tags        # Ollama отвечает
ollama ps                                   # модель на 100% GPU
curl http://127.0.0.1:5678/healthz          # n8n (путь может отличаться по версии)
```

Если `ollama ps` показывает меньше 100% GPU — уменьшите `OLLAMA_CONTEXT_LENGTH` до 8192 или возьмите модель поменьше. Для рутины 8k контекста более чем достаточно.
