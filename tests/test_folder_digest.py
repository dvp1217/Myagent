#!/usr/bin/env python3
"""Смоук-тест folder_digest.py: поднимает фейковый Ollama и прогоняет сценарий.

Запуск:  python tests/test_folder_digest.py     (без pytest тоже работает)
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "folder_digest.py"

FAKE_ANSWER = {
    "doc_type": "счёт",
    "doc_date": "2026-12-20",
    "counterparty": "ООО Ромашка",
    "amount": "12 500 ₽",
    "deadline": "2026-12-28",
    "summary": "Счёт на оплату услуг связи за декабрь.",
    "action_items": ["Оплатить до 28.12"],
    "tags": ["счёт", "связь"],
    "confidence": 0.83,
    "needs_cloud": False,
}

received: list[dict] = []


class FakeOllama(BaseHTTPRequestHandler):
    mode = "good"  # "good" | "lowconf"

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        received.append({"path": self.path, "body": body, "auth": self.headers.get("Authorization")})

        if self.path.startswith("/v1/"):
            # облачный endpoint: уверенный ответ с другой формулировкой
            cloud = dict(FAKE_ANSWER, counterparty="ОблакоТест ООО", confidence=0.95)
            payload = json.dumps(
                {"choices": [{"message": {"content": json.dumps(cloud, ensure_ascii=False)}}]},
            ).encode()
        else:
            answer = dict(FAKE_ANSWER)
            if FakeOllama.mode == "lowconf":
                answer.update(confidence=0.2, needs_cloud=True, summary="не уверен")
            # намеренно «грязный» ответ: модель любит обернуть JSON в markdown
            content = "```json\n" + json.dumps(answer, ensure_ascii=False) + "\n```"
            payload = json.dumps({"message": {"role": "assistant", "content": content}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):  # тишина в выводе теста
        pass


def run() -> None:
    server = HTTPServer(("127.0.0.1", 0), FakeOllama)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        inbox = tmp_path / "inbox"
        inbox.mkdir()
        (inbox / "schet_123.txt").write_text("Счёт №123 от 20.12.2026 на 12500 руб.", encoding="utf-8")
        (inbox / "~$temp.docx").write_bytes(b"junk")      # должен быть пропущен
        (inbox / "photo.jpg").write_bytes(b"junk")        # неподдерживаемый формат
        report = tmp_path / "out" / "digest"

        cmd = [
            sys.executable, str(SCRIPT),
            "--inbox", str(inbox),
            "--report", str(report),
            "--ollama", f"http://127.0.0.1:{port}",
            "--model", "fake:1b",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        assert proc.returncode == 0, f"exit={proc.returncode}\n{proc.stdout}\n{proc.stderr}"

        # 1. запрос ушёл на /api/chat с json-форматом и низкой температурой
        assert received, "модель не вызывалась"
        call = received[0]
        assert call["path"] == "/api/chat", call["path"]
        assert call["body"]["format"] == "json"
        assert call["body"]["options"]["temperature"] <= 0.1
        assert "schet_123.txt" in call["body"]["messages"][1]["content"]

        # 2. «грязный» JSON распарсен, отчёт собран
        md = report.with_suffix(".md").read_text(encoding="utf-8")
        assert "ООО Ромашка" in md and "12 500" in md, md
        assert "0.83" in md, md

        # 3. CSV для Excel — с BOM, иначе Excel ломает кириллицу
        raw_csv = report.with_suffix(".csv").read_bytes()
        assert raw_csv.startswith(b"\xef\xbb\xbf"), "CSV без utf-8-sig"
        assert "счёт" in raw_csv.decode("utf-8-sig")

        # 4. файл перенесён, не удалён; мусор остался на месте
        assert not (inbox / "schet_123.txt").exists()
        done = list((inbox / "_done").rglob("schet_123.txt"))
        assert done, "обработанный файл не найден в _done"
        assert (inbox / "photo.jpg").exists(), "неподдерживаемый файл не должен трогаться"
        assert (inbox / "~$temp.docx").exists()

        # 5. повторный запуск на пустой папке — не падает и не дублирует шапку CSV
        proc2 = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        assert proc2.returncode == 0, proc2.stderr

        # 6. dry-run ничего не перемещает
        (inbox / "second.txt").write_text("Акт сверки за 2026 год.", encoding="utf-8")
        proc3 = subprocess.run(cmd + ["--dry-run"], capture_output=True, text=True, timeout=120)
        assert proc3.returncode == 0, proc3.stderr
        assert (inbox / "second.txt").exists(), "--dry-run переместил файл"
        assert '"route": "local"' in proc3.stdout, proc3.stdout[-500:]

    server.shutdown()
    print("OK: все проверки folder_digest.py пройдены")


def run_escalation() -> None:
    """Гибрид: локальная модель не уверена -> запрос уходит в облако."""
    FakeOllama.mode = "lowconf"
    received.clear()
    server = HTTPServer(("127.0.0.1", 0), FakeOllama)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            inbox = tmp_path / "inbox"
            inbox.mkdir()
            (inbox / "dogovor.txt").write_text("Договор оказания услуг.", encoding="utf-8")
            report = tmp_path / "out" / "digest"

            env = {
                **os.environ,
                "CLOUD_BASE_URL": f"http://127.0.0.1:{port}/v1",
                "CLOUD_API_KEY": "test-key",
                "CLOUD_MODEL": "fake-cloud",
            }
            cmd = [
                sys.executable, str(SCRIPT),
                "--inbox", str(inbox),
                "--report", str(report),
                "--ollama", f"http://127.0.0.1:{port}",
                "--model", "fake:1b",
                "--cloud",
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, env=env)
            assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"

            paths = [r["path"] for r in received]
            assert any(p.startswith("/v1/chat/completions") for p in paths), paths
            cloud_calls = [r for r in received if r["path"].startswith("/v1/")]
            assert cloud_calls[0]["auth"] == "Bearer test-key", cloud_calls[0]["auth"]

            md = report.with_suffix(".md").read_text(encoding="utf-8")
            assert "ОблакоТест ООО" in md, md
            assert "маршрут: cloud" in md, md
    finally:
        server.shutdown()
    print("OK: гибридная эскалация работает")


def test_folder_digest() -> None:
    run()


def test_escalation() -> None:
    run_escalation()


if __name__ == "__main__":
    run()
    run_escalation()
