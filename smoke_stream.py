"""Проверка потоковой передачи через прокси: SSE, куски, время до первого байта."""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TMP = Path(tempfile.mkdtemp(prefix="stream-"))
CONF = TMP / "conf.yaml"
MODULES = TMP / "modules"
TOKEN = "stream-token"

failures = []


def check(name, ok, detail=""):
    print(f"[{'ok  ' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        failures.append(name)


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# Модуль, который отдаёт SSE медленно: 5 кусков по 0.4 с.
repo = TMP / "sse-module"
repo.mkdir()
(repo / "bot.py").write_text(
    "import os, time\n"
    "from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer\n"
    "\n"
    "PORT = int(os.environ['PANEL_MODULE_PORT'])\n"
    "DELAY = 0.4\n"
    "\n"
    "class H(BaseHTTPRequestHandler):\n"
    "    protocol_version = 'HTTP/1.1'\n"
    "    def do_GET(self):\n"
    "        if self.path.startswith('/sse'):\n"
    "            self.send_response(200)\n"
    "            self.send_header('Content-Type', 'text/event-stream')\n"
    "            self.send_header('Transfer-Encoding', 'chunked')\n"
    "            self.end_headers()\n"
    "            for i in range(5):\n"
    "                chunk = ('data: token-%d\\n\\n' % i).encode()\n"
    "                self.wfile.write(('%x\\r\\n' % len(chunk)).encode() + chunk + b'\\r\\n')\n"
    "                self.wfile.flush()\n"
    "                time.sleep(DELAY)\n"
    "            self.wfile.write(b'0\\r\\n\\r\\n')\n"
    "            self.wfile.flush()\n"
    "            return\n"
    "        if self.path.startswith('/big'):\n"
    "            body = b'x' * (2 * 1024 * 1024)\n"
    "            self.send_response(200)\n"
    "            self.send_header('Content-Type', 'application/octet-stream')\n"
    "            self.send_header('Content-Length', str(len(body)))\n"
    "            self.end_headers()\n"
    "            self.wfile.write(body)\n"
    "            return\n"
    "        if self.path.startswith('/small'):\n"
    "            body = b'small-ok'\n"
    "            self.send_response(200)\n"
    "            self.send_header('Content-Type', 'text/plain')\n"
    "            self.send_header('Content-Length', str(len(body)))\n"
    "            self.end_headers()\n"
    "            self.wfile.write(body)\n"
    "            return\n"
    "        self.send_response(404); self.send_header('Content-Length','0'); self.end_headers()\n"
    "    def log_message(self, *a): pass\n"
    "\n"
    "ThreadingHTTPServer(('127.0.0.1', PORT), H).serve_forever()\n",
    encoding="utf-8",
)
(repo / "module.yaml").write_text(
    "name: SSE module\nentry: bot.py\nweb: true\npublic: true\n", encoding="utf-8"
)

for args in (["init", "-q", "-b", "main"], ["add", "."],
             ["-c", "user.email=t@e.st", "-c", "user.name=T", "commit", "-q", "-m", "i"]):
    subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)

CONF.write_text(f"modules:\n  - repo: {repo.as_uri()}\n", encoding="utf-8")
panel_port = free_port()

env = dict(os.environ)
env.update({
    "BOT_CONF_FILE": str(CONF),
    "BOT_MODULES_DIR": str(MODULES),
    "ADMIN_TOKEN_OWNER": TOKEN,
    "PORT": str(panel_port),
    "RENDER_EXTERNAL_URL": "",
    "SELF_URL": "",
    "PYTHONIOENCODING": "utf-8",
    "PYTHONUNBUFFERED": "1",
})

panel = subprocess.Popen(
    [sys.executable, "-u", "main.py"],
    cwd=str(ROOT), stdin=subprocess.DEVNULL,
    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    text=True, encoding="utf-8", errors="replace", env=env,
)
log: list[str] = []
threading.Thread(target=lambda: [log.append(l.rstrip()) for l in panel.stdout], daemon=True).start()

base = f"http://127.0.0.1:{panel_port}"
KEY = "sse-module"


try:
    ready = False
    deadline = time.time() + 90
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base}/health", timeout=2) as r:
                if r.status == 200:
                    ready = True
                    break
        except Exception:
            time.sleep(0.5)
    check("панель поднялась", ready)

    up = False
    deadline = time.time() + 180
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base}/m/{KEY}/small", timeout=10) as r:
                if r.status == 200:
                    up = True
                    break
        except Exception:
            time.sleep(2)
    check("модуль отвечает через прокси", up)

    # === 1. SSE: первый кусок должен прийти сразу, не через 2 секунды ===
    # Читаем через http.client по байту: urllib.read(64) ждёт наполнения
    # буфера и искажает картину, а настоящие SSE-клиенты так не делают.
    import http.client

    started = time.monotonic()
    conn = http.client.HTTPConnection("127.0.0.1", panel_port, timeout=90)
    conn.request("GET", f"/m/{KEY}/sse")
    resp = conn.getresponse()

    first_at = None
    body_parts: list[bytes] = []
    stamps: list[float] = []
    while True:
        byte = resp.read(1)
        if not byte:
            break
        now = time.monotonic() - started
        if first_at is None:
            first_at = now
        body_parts.append(byte)
        if not stamps or now - stamps[-1] > 0.2:
            stamps.append(now)

    total_elapsed = time.monotonic() - started
    conn.close()
    joined = b"".join(body_parts).decode("utf-8", "replace")

    check("SSE-поток прочитан", bool(joined), "пусто")
    check("первый байт пришёл сразу (поток, не буфер)",
          first_at is not None and first_at < 1.0,
          f"через {first_at:.2f} с" if first_at else "не пришёл")

    check("все 5 событий дошли", joined.count("data: token-") == 5, repr(joined[:120]))
    check("порядок событий сохранён",
          all(f"token-{i}" in joined for i in range(5)), repr(joined[:160]))
    check("поток шёл во времени, а не мгновенно",
          total_elapsed > 1.5, f"всего {total_elapsed:.2f} с")
    check("куски приходили постепенно", len(stamps) >= 4,
          f"моментов: {['%.2f' % s for s in stamps]}")

    # === 2. Большой ответ: 2 МБ не теряются ===
    with urllib.request.urlopen(f"{base}/m/{KEY}/big", timeout=60) as r:
        data = r.read()
    check("большой ответ (2 МБ) цел", len(data) == 2 * 1024 * 1024, f"{len(data)} байт")

    # === 3. Обычный ответ ===
    with urllib.request.urlopen(f"{base}/m/{KEY}/small", timeout=30) as r:
        body = r.read().decode()
    check("обычный ответ доходит", body == "small-ok", repr(body[:60]))

    # === 4. 404 пробрасывается ===
    try:
        urllib.request.urlopen(f"{base}/m/{KEY}/nope", timeout=30)
        code = 200
    except urllib.error.HTTPError as e:
        code = e.code
    check("404 от модуля доходит", code == 404, str(code))

    # === 5. панель не сломалась ===
    with urllib.request.urlopen(f"{base}/api/modules.json?token={TOKEN}", timeout=20) as r:
        mods = {m["key"]: m for m in json.loads(r.read())["modules"]}
    check("модуль running", mods.get(KEY, {}).get("state") == "running",
          str(mods.get(KEY, {}).get("state")))

finally:
    panel.terminate()
    try:
        panel.communicate(timeout=15)
    except subprocess.TimeoutExpired:
        panel.kill()
        panel.communicate()
    if failures:
        print()
        print("ЛОГ (последние 15):")
        for line in log[-15:]:
            print("  ", line[:160])
    shutil.rmtree(TMP, ignore_errors=True)

print()
if failures:
    print(f"ПРОВАЛЕНО: {len(failures)} — {', '.join(failures)}")
    sys.exit(1)
print("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ")
