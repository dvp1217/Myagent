# Тюнинг Ollama под RTX 4060 8 ГБ + 32 ГБ RAM.
# Запуск в PowerShell:  powershell -ExecutionPolicy Bypass -File .\setup-ollama.ps1
# После выполнения один раз перезапустите приложение Ollama (или перезагрузитесь).

$ErrorActionPreference = "Stop"

Write-Host "== Проверка GPU ==" -ForegroundColor Cyan
nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv

# --- Бюджет VRAM: ~7 ГБ под веса + KV-кэш ---
# flash attention + q8_0 KV-кэш: примерно вдвое меньше памяти на контекст
setx OLLAMA_FLASH_ATTENTION 1        | Out-Null
setx OLLAMA_KV_CACHE_TYPE q8_0       | Out-Null
# одна модель, один поток запросов -> никакой конкуренции за VRAM
setx OLLAMA_NUM_PARALLEL 1           | Out-Null
setx OLLAMA_MAX_LOADED_MODELS 1      | Out-Null
# держать модель в памяти 30 минут между запросами (агентные петли)
setx OLLAMA_KEEP_ALIVE 30m           | Out-Null
# контекст 16k: с 8 ГБ VRAM больше не влезает вместе с весами 9B.
# Для MoE-моделей с выгрузкой в RAM можно поднять до 32768.
setx OLLAMA_CONTEXT_LENGTH 16384     | Out-Null

Write-Host "Переменные окружения записаны (нужен перезапуск Ollama)." -ForegroundColor Green

# --- Стартовый набор моделей ---
# Основная: всё в VRAM, ~6.6 ГБ
ollama pull qwen3.5:9b

# Лёгкая: когда GPU занят / нужна скорость
ollama pull qwen3.5:4b

# Эмбеддинги для RAG по документам
ollama pull bge-m3

# --- По желанию, вручную (много места на диске) ---
# ollama pull gpt-oss:20b                # агентная, ~13 ГБ, часть слоёв в RAM
# ollama pull qwen3.6-35b-a3b            # MoE, ~20 ГБ, «умная», 10-20 ток/с

Write-Host ""
Write-Host "== Что загружено ==" -ForegroundColor Cyan
ollama list

Write-Host ""
Write-Host "Дальше:" -ForegroundColor Yellow
Write-Host "  1) ollama run qwen3.5:9b     -> задайте вопрос"
Write-Host "  2) ollama ps                 -> должно быть 100% GPU"
Write-Host "  3) cp starter/.env.example starter/.env  и заполните WEBUI_SECRET_KEY"
Write-Host "  4) docker compose -f starter/docker-compose.yml up -d"
Write-Host "  5) http://localhost:3000"
