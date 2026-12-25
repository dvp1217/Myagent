#!/usr/bin/env python3
"""folder_digest.py — локальный агент для рутины: папка -> разбор документов -> отчёт.

Сценарий: вы кидаете файлы (сканы счетов, договоры, письма, заметки) в папку inbox.
Скрипт извлекает текст, просит локальную модель (Ollama) вернуть строгий JSON
(тип документа, дата, контрагент, сумма, срок, суть, действия), пишет результат
в Markdown + CSV для Excel и переносит обработанные файлы в _done/.

Гибридный режим (--cloud): если локальная модель не смогла отдать валидный JSON,
или её уверенность ниже порога, или она сама пометила needs_cloud — запрос
эскалируется в облачный OpenAI-совместимый endpoint. По умолчанию выключен.

Гарантии:
  * файлы НЕ удаляются никогда — только переносятся;
  * при ошибке файл уходит в _failed/, отчёт всё равно пишется;
  * --dry-run ничего не меняет на диске.

Запуск:
  python folder_digest.py --inbox C:\\agent\\inbox --dry-run
  python folder_digest.py --inbox C:\\agent\\inbox --report C:\\agent\\reports\\digest

Переменные окружения для облачной эскалации:
  CLOUD_BASE_URL  (например https://api.openai.com/v1)
  CLOUD_API_KEY
  CLOUD_MODEL     (например gpt-4.1-mini)
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import re
import shutil
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

SUPPORTED = {
    ".txt", ".md", ".markdown", ".csv", ".log", ".json",
    ".html", ".htm", ".pdf", ".docx",
}
SKIP_PREFIXES = ("~$", ".")          # временные файлы Office, скрытые
MAX_CHARS = 12_000                   # ~4k токенов: влезает в контекст 8k
DEFAULT_MODEL = "qwen3.5:9b"
DEFAULT_OLLAMA = "http://127.0.0.1:11434"

SYSTEM_PROMPT = """Ты — аккуратный ассистент, который разбирает документы и извлекает данные.
Отвечай ТОЛЬКО валидным JSON без пояснений и без markdown-обёрток, строго по схеме:

{
  "doc_type": "счёт | договор | письмо | акт | отчёт | заметка | прочее",
  "doc_date": "ГГГГ-ММ-ДД или null",
  "counterparty": "название организации/человека или null",
  "amount": "число со знаком валюты или null",
  "deadline": "ГГГГ-ММ-ДД или null",
  "summary": "суть в 1-3 предложениях, по-русски",
  "action_items": ["конкретные действия, если есть"],
  "tags": ["2-5 коротких тегов"],
  "confidence": 0.0,
  "needs_cloud": false
}

Правила:
- Ничего не выдумывай. Если данных нет — null или пустой список.
- confidence — твоя честная уверенность от 0 до 1 в корректности разбора.
- needs_cloud = true, если документ нечитаем, обрезан или слишком сложен для уверенного разбора."""


# --------------------------------------------------------------------------
# Ввод-вывод с моделью
# --------------------------------------------------------------------------
def post_json(url: str, payload: dict, headers: dict, timeout: int) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def ask_ollama(base: str, model: str, text: str, filename: str, timeout: int) -> str:
    payload = {
        "model": model,
        "stream": False,
        "format": "json",
        "options": {"temperature": 0.1, "num_ctx": 8192},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"Файл: {filename}\n\n---\n{text}"},
        ],
    }
    out = post_json(
        f"{base.rstrip('/')}/api/chat",
        payload,
        {"Content-Type": "application/json"},
        timeout,
    )
    return (out.get("message") or {}).get("content", "")


def ask_cloud(text: str, filename: str, timeout: int) -> str:
    base = os.environ.get("CLOUD_BASE_URL", "").rstrip("/")
    key = os.environ.get("CLOUD_API_KEY", "")
    model = os.environ.get("CLOUD_MODEL", "")
    if not (base and key and model):
        raise RuntimeError(
            "эскалация запрошена, но CLOUD_BASE_URL / CLOUD_API_KEY / CLOUD_MODEL не заданы"
        )
    payload = {
        "model": model,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"Файл: {filename}\n\n---\n{text}"},
        ],
    }
    out = post_json(
        f"{base}/chat/completions",
        payload,
        {"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        timeout,
    )
    return out["choices"][0]["message"]["content"]


def parse_json_loose(raw: str) -> dict | None:
    """Модели любят добавлять ```json ... ``` и текст вокруг. Достаём объект."""
    if not raw:
        return None
    cleaned = raw.strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.MULTILINE)
    try:
        obj = json.loads(cleaned)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        pass
    start = cleaned.find("{")
    if start < 0:
        return None
    depth = 0
    for i, ch in enumerate(cleaned[start:], start):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    obj = json.loads(cleaned[start:i + 1])
                    return obj if isinstance(obj, dict) else None
                except json.JSONDecodeError:
                    return None
    return None


# --------------------------------------------------------------------------
# Извлечение текста
# --------------------------------------------------------------------------
def extract_text(path: Path, max_chars: int = MAX_CHARS) -> str:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        try:
            from pypdf import PdfReader  # type: ignore
        except ImportError as exc:
            raise RuntimeError("нужен пакет pypdf: pip install -r scripts/requirements.txt") from exc
        reader = PdfReader(str(path))
        chunks = [(page.extract_text() or "") for page in reader.pages[:40]]
        text = "\n".join(chunks)
    elif suffix == ".docx":
        try:
            import docx  # type: ignore
        except ImportError as exc:
            raise RuntimeError("нужен пакет python-docx: pip install -r scripts/requirements.txt") from exc
        document = docx.Document(str(path))
        text = "\n".join(p.text for p in document.paragraphs)
        for table in document.tables:
            for row in table.rows:
                text += "\n" + " | ".join(cell.text for cell in row.cells)
    elif suffix in {".html", ".htm"}:
        raw = path.read_text(encoding="utf-8", errors="replace")
        raw = re.sub(r"(?is)<(script|style).*?</\1>", " ", raw)
        text = re.sub(r"(?s)<[^>]+>", " ", raw)
        text = re.sub(r"\s+", " ", text)
    else:
        text = path.read_text(encoding="utf-8", errors="replace")

    text = text.strip()
    if len(text) > max_chars:
        text = text[:max_chars] + "\n\n[... текст обрезан ...]"
    return text


# --------------------------------------------------------------------------
# Результат по одному файлу
# --------------------------------------------------------------------------
@dataclass
class Result:
    file: str
    route: str = "local"
    error: str = ""
    data: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.error and bool(self.data)

    def get(self, key: str, default=None):
        value = self.data.get(key, default)
        return default if value is None else value


def confidence_of(res: Result) -> float:
    try:
        return float(res.data.get("confidence", 0.0))
    except (TypeError, ValueError):
        return 0.0


def should_escalate(res: Result, threshold: float) -> bool:
    if res.error or not res.data:
        return True
    if bool(res.data.get("needs_cloud")):
        return True
    return confidence_of(res) < threshold


# --------------------------------------------------------------------------
# Отчёты
# --------------------------------------------------------------------------
CSV_FIELDS = [
    "processed_at", "file", "doc_type", "doc_date", "counterparty",
    "amount", "deadline", "summary", "actions", "tags", "confidence",
    "route", "error",
]


def write_markdown(report: Path, results: list[Result], stamp: str) -> None:
    report.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"\n## {stamp} — файлов: {len(results)}\n"]
    ok = sum(1 for r in results if r.ok)
    lines.append(f"Разобрано: {ok} · ошибок: {len(results) - ok}\n")
    for res in results:
        lines.append(f"### {res.file}")
        if res.error:
            lines.append(f"- ⚠️ **Ошибка:** {res.error}")
        else:
            if res.get("doc_type"):
                lines.append(f"- Тип: {res.get('doc_type')}")
            if res.get("doc_date"):
                lines.append(f"- Дата документа: {res.get('doc_date')}")
            if res.get("counterparty"):
                lines.append(f"- Контрагент: {res.get('counterparty')}")
            if res.get("amount"):
                lines.append(f"- Сумма: {res.get('amount')}")
            if res.get("deadline"):
                lines.append(f"- Срок: {res.get('deadline')}")
            if res.get("summary"):
                lines.append(f"- **Суть:** {res.get('summary')}")
            actions = res.get("action_items", [])
            if isinstance(actions, list) and actions:
                lines.append("- Действия: " + "; ".join(str(a) for a in actions))
            tags = res.get("tags", [])
            if isinstance(tags, list) and tags:
                lines.append("- Теги: " + ", ".join(str(t) for t in tags))
            lines.append(f"- Уверенность: {confidence_of(res):.2f} · маршрут: {res.route}")
        lines.append("")
    with report.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def write_csv(report_csv: Path, results: list[Result], stamp: str) -> None:
    report_csv.parent.mkdir(parents=True, exist_ok=True)
    new_file = not report_csv.exists()
    # utf-8-sig: чтобы Excel не превращал кириллицу в кашу
    with report_csv.open("a", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        if new_file:
            writer.writeheader()
        for res in results:
            actions = res.get("action_items", [])
            tags = res.get("tags", [])
            writer.writerow({
                "processed_at": stamp,
                "file": res.file,
                "doc_type": res.get("doc_type", ""),
                "doc_date": res.get("doc_date", ""),
                "counterparty": res.get("counterparty", ""),
                "amount": res.get("amount", ""),
                "deadline": res.get("deadline", ""),
                "summary": res.get("summary", ""),
                "actions": "; ".join(map(str, actions)) if isinstance(actions, list) else "",
                "tags": ", ".join(map(str, tags)) if isinstance(tags, list) else "",
                "confidence": f"{confidence_of(res):.2f}",
                "route": res.route,
                "error": res.error,
            })


# --------------------------------------------------------------------------
# Основной цикл
# --------------------------------------------------------------------------
def collect(inbox: Path, limit: int | None) -> list[Path]:
    files = []
    for path in sorted(inbox.iterdir()):
        if not path.is_file():
            continue
        if path.name.startswith(SKIP_PREFIXES):
            continue
        if path.suffix.lower() not in SUPPORTED:
            continue
        files.append(path)
    return files[:limit] if limit else files


def move_to(path: Path, target_dir: Path, stamp_day: str) -> Path:
    target = target_dir / stamp_day
    target.mkdir(parents=True, exist_ok=True)
    dest = target / path.name
    counter = 1
    while dest.exists():
        dest = target / f"{path.stem}_{counter}{path.suffix}"
        counter += 1
    shutil.move(str(path), str(dest))
    return dest


def process_file(
    path: Path,
    model: str,
    ollama: str,
    threshold: float,
    use_cloud: bool,
    timeout: int,
) -> Result:
    res = Result(file=path.name)
    try:
        text = extract_text(path)
    except Exception as exc:  # noqa: BLE001 — хотим отчёт, а не падение
        res.error = f"не удалось прочитать файл: {exc}"
        return res

    if not text:
        res.error = "файл пустой или текст не распознан (для сканов нужен OCR)"
        return res

    try:
        raw = ask_ollama(ollama, model, text, path.name, timeout)
        res.data = parse_json_loose(raw) or {}
        res.route = "local"
        if not res.data:
            res.error = "модель вернула не-JSON"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        res.error = f"Ollama недоступна: {exc}"

    if use_cloud and should_escalate(res, threshold):
        try:
            raw = ask_cloud(text, path.name, timeout)
            data = parse_json_loose(raw)
            if data:
                res.data = data
                res.route = "cloud"
                res.error = ""
        except Exception as exc:  # noqa: BLE001
            # локальный результат (если был) сохраняем, добавляем пометку
            res.error = res.error or f"эскалация не удалась: {exc}"
            res.route = "local+failed-cloud"

    return res


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Разбор документов из папки локальной моделью + гибридная эскалация.",
    )
    parser.add_argument("--inbox", required=True, help="папка с входящими файлами")
    parser.add_argument("--report", default="digest", help="базовое имя отчёта (без расширения)")
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"модель Ollama (по умолчанию {DEFAULT_MODEL})")
    parser.add_argument("--ollama", default=DEFAULT_OLLAMA, help="URL Ollama")
    parser.add_argument("--threshold", type=float, default=0.6, help="порог уверенности для эскалации")
    parser.add_argument("--cloud", action="store_true", help="разрешить эскалацию в облако")
    parser.add_argument("--limit", type=int, default=None, help="обработать не больше N файлов")
    parser.add_argument("--timeout", type=int, default=180, help="таймаут одного запроса, сек")
    parser.add_argument("--dry-run", action="store_true", help="ничего не перемещать")
    parser.add_argument("--no-move", action="store_true", help="не перемещать файлы после разбора")
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass

    inbox = Path(args.inbox).expanduser()
    if not inbox.is_dir():
        print(f"Папка не найдена: {inbox}", file=sys.stderr)
        return 2

    files = collect(inbox, args.limit)
    if not files:
        print(f"В {inbox} нет подходящих файлов.")
        return 0

    now = dt.datetime.now()
    stamp = now.strftime("%Y-%m-%d %H:%M")
    day = now.strftime("%Y-%m-%d")

    results: list[Result] = []
    for path in files:
        print(f"→ {path.name}", flush=True)
        res = process_file(path, args.model, args.ollama, args.threshold, args.cloud, args.timeout)
        results.append(res)
        status = "ok" if res.ok else f"ошибка: {res.error}"
        print(f"   {status} [{res.route}]", flush=True)

        if not args.dry_run and not args.no_move:
            target_dir = inbox / ("_failed" if not res.ok else "_done")
            try:
                move_to(path, target_dir, day)
            except OSError as exc:
                print(f"   не удалось переместить: {exc}", file=sys.stderr)

    if args.dry_run:
        payload = [{"file": r.file, "route": r.route, "error": r.error, "data": r.data} for r in results]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    report_md = Path(args.report).with_suffix(".md")
    report_csv = Path(args.report).with_suffix(".csv")
    write_markdown(report_md, results, stamp)
    write_csv(report_csv, results, stamp)
    print(f"\nОтчёт: {report_md} и {report_csv}")
    print(f"Обработано: {len(results)}, ошибок: {sum(1 for r in results if not r.ok)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
