# Myagent

Локальный AI-агент на домашнем ПК: план сборки, стартовая конфигурация и рабочие заметки.

**Железо:** i5-13400 · 32 ГБ RAM · RTX 4060 8 ГБ · SSD 500 ГБ

## С чего начать

- **[PLAN.md](PLAN.md)** — оценка железа, выбор моделей, архитектура, план на 2–3 недели, безопасность.
- **[starter/README.md](starter/README.md)** — как поднять Ollama + Open WebUI + n8n.

## Коротко

```powershell
powershell -ExecutionPolicy Bypass -File .\starter\setup-ollama.ps1
Copy-Item .\starter\.env.example .\starter\.env   # впишите WEBUI_SECRET_KEY
docker compose -f .\starter\docker-compose.yml up -d
```

Open WebUI — http://localhost:3000 · n8n — http://localhost:5678

## Принцип

1. Сначала **детерминированные сценарии** (n8n + локальная модель внутри пайплайна) — 90% пользы.
2. Потом **свободный агент** с 3–5 инструментами через MCP.
3. Компьютер-контроль (UI-TARS) — в последнюю очередь и в песочнице.

На 8 ГБ VRAM комфортно живут модели 8–9B в Q4 (`qwen3.5:9b`), а MoE 30–35B-A3B с выгрузкой в RAM даёт «умный» режим за счёт ваших 32 ГБ системной памяти.
