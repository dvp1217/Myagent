# Starter: Ollama + Open WebUI + n8n на одной машине

Три контейнера поверх нативного Ollama. Ollama ставится в Windows напрямую — так GPU (CUDA) работает; в Docker Desktop на Windows проброса GPU нет.

## Быстрый старт

```powershell
# 0. предпосылки: Ollama для Windows, Docker Desktop (WSL2), NVIDIA-драйвер
$PSVersionTable.PSVersion   # 5.1+ подходит

# 1. тюнинг Ollama + стартовые модели
powershell -ExecutionPolicy Bypass -File .\starter\setup-ollama.ps1
# перезапустите Ollama из трея

# 2. секреты
Copy-Item .\starter\.env.example .\starter\.env
# впишите свой WEBUI_SECRET_KEY

# 3. поднять сервисы
docker compose -f .\starter\docker-compose.yml up -d

# 4. интерфейсы
#    Open WebUI : http://localhost:3000
#    n8n        : http://localhost:5678
```

Первый зарегистрированный пользователь Open WebUI становится администратором. `ENABLE_SIGNUP=false` закрывает регистрацию после этого.

## Подключение модели

| Куда | Base URL | Модель |
|---|---|---|
| Open WebUI | подхватывается автоматически (`OLLAMA_BASE_URL`) | `qwen3.5:9b`, `qwen3.5:4b` |
| n8n (нода OpenAI / AI Agent) | `http://host.docker.internal:11434/v1` | `qwen3.5:9b` |
| Cline / OpenCode / Continue | `http://localhost:11434/v1` | `qwen3.5:9b`, `gpt-oss:20b` |

Для tool-calling в n8n: temperature `0.1`, максимум 3–5 инструментов, контекст 16–32k.

## MCP-инструменты

Open WebUI поддерживает MCP нативно (тип **MCP (Streamable HTTP)**, Admin → Integrations → External Tool Server).

Для stdio-серверов (большинство) нужен прокси:

```bash
pip install mcpo
mcpo --port 8080 -- npx -y @modelcontextprotocol/server-filesystem C:\agent-work
```

И уже `http://host.docker.internal:8080` регистрируется как tool-сервер. Важно: URL должен быть доступен **из контейнера**, не только из браузера.

## Типовые проблемы

| Симптом | Причина / решение |
|---|---|
| Open WebUI не видит модели | Ollama слушает только 127.0.0.1 → `setx OLLAMA_HOST 0.0.0.0`, перезапуск |
| Модель отвечает, но медленно, `ollama ps` показывает `<100% GPU` | Не хватило VRAM: уменьшить `OLLAMA_CONTEXT_LENGTH`, закрыть браузер с видео, взять 4B |
| Модель не вызывает инструменты | Нет тега `tools` у модели, либо контекст мал для схем инструментов, либо temperature высокий |
| `docker compose` ругается на `WEBUI_SECRET_KEY` | Не создан `starter/.env` |
| n8n не достучался до Ollama | Использовать `host.docker.internal`, а не `localhost` |
| Мало места на диске | `ollama rm <model>`, `docker system prune -a` |

## Что дальше

1. Загрузить 5–10 своих документов в Open WebUI, проверить RAG на вопросе, ответ на который вы знаете.
2. Собрать в n8n один сценарий «папка → модель → результат» и запустить по расписанию.
3. Только после этого — MCP-инструменты и агентные петли; по одному серверу за раз.
