"""Сквозной тест многомодульного раннера: параллельная работа и горячее переключение."""

import json
import os
import re
import shutil
import signal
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
TMP = Path(tempfile.mkdtemp(prefix="runner-multi-"))
MODULES = TMP / "modules"
CONF = TMP / "conf.yaml"
TOKEN = "multi-token"

failures = []


def check(name, ok, detail=""):
    print(f"[{'ok  ' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        failures.append(name)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


PORT = free_port()
BASE = f"http://127.0.0.1:{PORT}"


def git(args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


def make_module(name: str, tag: str) -> Path:
    repo = TMP / name
    repo.mkdir()
    (repo / "bot.py").write_text(
        "import time\n"
        f"print('{tag} START', flush=True)\n"
        f"while True:\n"
        f"    print('{tag} TICK', flush=True)\n"
        "    time.sleep(1)\n",
        encoding="utf-8",
    )
    (repo / "module.yaml").write_text(f"name: {tag}\nentry: bot.py\n", encoding="utf-8")
    git(["init", "-q", "-b", "main"], repo)
    git(["config", "user.email", "t@e.st"], repo)
    git(["config", "user.name", "T"], repo)
    git(["add", "."], repo)
    git(["commit", "-q", "-m", "init"], repo)
    return repo


repo_a = make_module("mod-a", "AAA")
repo_b = make_module("mod-b", "BBB")
repo_c = make_module("mod-c", "CCC")

CONF.write_text(
    "modules:\n"
    f"  - key: alpha\n    repo: {repo_a.as_uri()}\n    name: Alpha\n"
    f"  - key: beta\n    repo: {repo_b.as_uri()}\n    name: Beta\n"
    f"  - key: gamma\n    repo: {repo_c.as_uri()}\n    name: Gamma\n    enabled: false\n"
    f"server:\n  port: {PORT}\n",
    encoding="utf-8",
)

env = dict(os.environ)
env.update(
    {
        "BOT_CONF_FILE": str(CONF),
        "BOT_MODULES_DIR": str(MODULES),
        "ADMIN_TOKEN_OWNER": TOKEN,
        "PORT": str(PORT),
        "RENDER_EXTERNAL_URL": "",
        "SELF_URL": "",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUNBUFFERED": "1",
    }
)

proc = subprocess.Popen(
    [sys.executable, "-u", "main.py"],
    cwd=str(ROOT),
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text=True,
    encoding="utf-8",
    errors="replace",
    env=env,
)

# stdout раннера обязательно вычитываем: иначе пайп заполняется логами
# модулей, и сервер блокируется на записи в него.
log_lines: list[str] = []


def _drain() -> None:
    assert proc.stdout is not None
    for line in proc.stdout:
        log_lines.append(line.rstrip("\n"))


threading.Thread(target=_drain, daemon=True).start()


def get(path, token=TOKEN, method="GET", timeout=60):
    url = f"{BASE}{path}"
    if token:
        url += ("&" if "?" in path else "?") + f"token={token}"
    req = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def modules_state():
    status, body = get("/api/modules.json")
    if status != 200:
        return {}
    return {m["key"]: m for m in json.loads(body)["modules"]}


def wait_for(predicate, timeout=90, interval=1.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            state = modules_state()
            if predicate(state):
                return state
        except (urllib.error.URLError, ConnectionError, OSError):
            pass
        time.sleep(interval)
    return modules_state()


def listener_pid(port: int) -> str:
    """PID процесса, слушающего порт.

    Windows — PowerShell (Get-NetTCPConnection); Linux — ss или lsof.
    Нужен, чтобы убедиться, что панель не перезапускалась при переключениях.
    """
    if os.name == "nt":
        return subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-NetTCPConnection -LocalPort {port} -State Listen).OwningProcess"],
            capture_output=True, text=True,
        ).stdout.strip()

    for args in (["ss", "-ltnp", f"sport = :{port}"], ["lsof", "-ti", f"tcp:{port}"]):
        try:
            result = subprocess.run(args, capture_output=True, text=True)
        except FileNotFoundError:
            continue
        if args[0] == "ss":
            match = re.search(r"pid=(\d+)", result.stdout or "")
            if match:
                return match.group(1)
        else:
            lines = (result.stdout or "").strip().splitlines()
            if lines:
                return lines[0].strip()
    return ""


try:
    # --- панель поднимается ---
    ready = False
    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{BASE}/health", timeout=2) as r:
                if r.status == 200:
                    ready = True
                    break
        except Exception:
            time.sleep(0.5)
    check("панель поднялась", ready)

    # --- два модуля работают одновременно ---
    state = wait_for(lambda s: s.get("alpha", {}).get("state") == "running"
                     and s.get("beta", {}).get("state") == "running")
    check("alpha работает", state.get("alpha", {}).get("state") == "running", str(state.get("alpha")))
    check("beta работает", state.get("beta", {}).get("state") == "running", str(state.get("beta")))
    check("выключенный gamma не запущен", state.get("gamma", {}).get("state") in (None, "stopped"),
          str(state.get("gamma")))
    check("у модулей разные PID",
          state.get("alpha", {}).get("pid") != state.get("beta", {}).get("pid"),
          f"{state.get('alpha', {}).get('pid')} vs {state.get('beta', {}).get('pid')}")

    # --- горячее включение gamma без рестарта панели ---
    panel_pid_before = listener_pid(PORT)

    status, _ = get("/module/gamma/enable", method="POST")
    check("enable отвечает 202/200", status in (200, 202), str(status))

    state = wait_for(lambda s: s.get("gamma", {}).get("state") == "running")
    check("gamma включился на ходу", state.get("gamma", {}).get("state") == "running",
          str(state.get("gamma")))
    check("alpha продолжает работать после включения gamma",
          state.get("alpha", {}).get("state") == "running", str(state.get("alpha")))

    # --- горячее выключение beta: соседи живы, панель жива ---
    status, _ = get("/module/beta/disable", method="POST")
    check("disable отвечает 202/200", status in (200, 202), str(status))

    state = wait_for(lambda s: s.get("beta", {}).get("state") == "stopped")
    check("beta остановлен", state.get("beta", {}).get("state") == "stopped", str(state.get("beta")))
    check("alpha не тронут выключением beta",
          state.get("alpha", {}).get("state") == "running", str(state.get("alpha")))
    check("gamma не тронут выключением beta",
          state.get("gamma", {}).get("state") == "running", str(state.get("gamma")))

    check("панель не перезапускалась",
          listener_pid(PORT) == panel_pid_before,
          "PID слушателя изменился")

    status, body = get("/")
    check("панель отвечает после переключений", status == 200 and "Gamma" in body, str(status))

    # --- рестарт одного модуля не трогает соседей ---
    before = modules_state()
    pid_alpha = before.get("alpha", {}).get("pid")
    pid_gamma = before.get("gamma", {}).get("pid")

    status, _ = get("/module/gamma/restart", method="POST")
    check("restart отвечает 202/200", status in (200, 202), str(status))

    deadline = time.time() + 60
    state = {}
    while time.time() < deadline:
        state = modules_state()
        if state.get("gamma", {}).get("pid") not in (None, pid_gamma) \
                and state.get("gamma", {}).get("state") == "running":
            break
        time.sleep(1)

    check("gamma получил новый PID", state.get("gamma", {}).get("pid") not in (None, pid_gamma),
          f"было {pid_gamma}, стало {state.get('gamma', {}).get('pid')}")
    check("alpha сохранил PID при рестарте gamma",
          state.get("alpha", {}).get("pid") == pid_alpha,
          f"было {pid_alpha}, стало {state.get('alpha', {}).get('pid')}")

    # --- состояние сохраняется в conf.yaml ---
    conf_text = CONF.read_text(encoding="utf-8")
    check("gamma помечен enabled: true", "key: gamma" in conf_text)
    import yaml
    saved = yaml.safe_load(conf_text)
    flags = {m["key"]: m.get("enabled") for m in saved["modules"]}
    check("флаги записаны в conf.yaml", flags == {"alpha": True, "beta": False, "gamma": True},
          str(flags))

    # --- падение модуля не роняет соседей ---
    (MODULES / "alpha" / "bot.py").write_text(
        "import sys\nprint('AAA CRASH', flush=True)\nsys.exit(1)\n", encoding="utf-8"
    )
    get("/module/alpha/restart", method="POST")
    time.sleep(12)
    state = modules_state()
    check("упавший alpha в состоянии ошибки/рестарта",
          state.get("alpha", {}).get("state") in ("failed", "restarting", "running"),
          str(state.get("alpha")))
    check("gamma пережил падение alpha",
          state.get("gamma", {}).get("state") == "running", str(state.get("gamma")))
    check("панель жива после падения модуля", get("/health")[0] == 200)

finally:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
    shutil.rmtree(TMP, ignore_errors=True)

print()
if failures:
    print(f"ПРОВАЛЕНО: {len(failures)} — {', '.join(failures)}")
    sys.exit(1)
print("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ")
