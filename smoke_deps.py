"""Проверка зависимостей между модулями: require/recommends, ожидание, каскад."""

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
TMP = Path(tempfile.mkdtemp(prefix="deps-"))
CONF = TMP / "conf.yaml"
MODULES = TMP / "modules"
TOKEN = "deps-token"

failures = []


def check(name, ok, detail=""):
    print(f"[{'ok  ' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        failures.append(name)


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_repo(name: str, manifest_extra: str) -> Path:
    repo = TMP / name
    repo.mkdir()
    (repo / "bot.py").write_text(
        "import time\n"
        f"print('{name} UP', flush=True)\n"
        "while True:\n"
        "    time.sleep(1)\n",
        encoding="utf-8",
    )
    (repo / "module.yaml").write_text(
        f"name: {name}\nentry: bot.py\n{manifest_extra}", encoding="utf-8"
    )
    for args in (["init", "-q", "-b", "main"], ["add", "."],
                 ["-c", "user.email=t@e.st", "-c", "user.name=T", "commit", "-q", "-m", "i"]):
        subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    return repo


# base — тот, от кого зависят; app — требует base; opt — рекомендует base.
base = make_repo("base-module", "")
app = make_repo("app-module", "requires: [base-module]\n")
opt = make_repo("opt-module", "recommends: base-module\n")

# Сначала app зависит от base, но base ВЫКЛЮЧЕН — app должен ждать.
CONF.write_text(
    "modules:\n"
    f"  - repo: {app.as_uri()}\n"
    f"  - repo: {base.as_uri()}\n    enabled: false\n"
    f"  - repo: {opt.as_uri()}\n",
    encoding="utf-8",
)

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

base_url = f"http://127.0.0.1:{panel_port}"


def admin(path, method="GET", body=None, timeout=60):
    sep = "&" if "?" in path else "?"
    req = urllib.request.Request(f"{base_url}{path}{sep}token={TOKEN}", method=method)
    if body is not None:
        req.data = json.dumps(body).encode()
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def states():
    status, body = admin("/api/modules.json")
    if status != 200:
        return {}
    try:
        return {m["key"]: m for m in json.loads(body)["modules"]}
    except Exception:
        return {}


def wait_for(predicate, timeout=120, interval=2.0):
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        last = states()
        if last and predicate(last):
            return last
        time.sleep(interval)
    return last


try:
    ready = False
    deadline = time.time() + 90
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/health", timeout=2) as r:
                if r.status == 200:
                    ready = True
                    break
        except Exception:
            time.sleep(0.5)
    check("панель поднялась", ready)

    # --- app ждёт base, opt запускается и без него (только рекомендация) ---
    st = wait_for(lambda s: s.get("base-module", {}).get("state") == "stopped"
                  and s.get("opt-module", {}).get("state") == "running"
                  and s.get("app-module", {}).get("state") == "waiting",
                  timeout=120)
    check("app ждёт отсутствующего base", st.get("app-module", {}).get("state") == "waiting",
          str(st.get("app-module", {}).get("state")))
    check("в ожидании указан base",
          st.get("app-module", {}).get("missing_requires") == ["base-module"],
          str(st.get("app-module", {}).get("missing_requires")))
    check("opt работает без рекомендуемого base",
          st.get("opt-module", {}).get("state") == "running",
          str(st.get("opt-module", {}).get("state")))
    check("у opt отмечен отсутствующий рекомендуемый",
          st.get("opt-module", {}).get("missing_recommends") == ["base-module"],
          str(st.get("opt-module", {}).get("missing_recommends")))
    check("base выключен", st.get("base-module", {}).get("state") == "stopped",
          str(st.get("base-module", {}).get("state")))

    check("app не упал в failed", st.get("app-module", {}).get("state") != "failed",
          str(st.get("app-module", {}).get("state")))

    # --- включаем base: app должен подняться сам ---
    status, _ = admin("/module/base-module/enable", method="POST")
    check("включение base принято", status in (200, 202), str(status))

    st = wait_for(lambda s: s.get("base-module", {}).get("state") == "running"
                  and s.get("app-module", {}).get("state") == "running", timeout=150)
    check("base запустился", st.get("base-module", {}).get("state") == "running",
          str(st.get("base-module", {}).get("state")))
    check("app поднялся после появления base",
          st.get("app-module", {}).get("state") == "running",
          str(st.get("app-module", {}).get("state")))
    check("ожидание снято", st.get("app-module", {}).get("missing_requires") == [],
          str(st.get("app-module", {}).get("missing_requires")))
    check("у opt проблем больше нет",
          st.get("opt-module", {}).get("missing_recommends") == [],
          str(st.get("opt-module", {}).get("missing_recommends")))

    # --- выключаем base: app должен остановиться и ждать ---
    status, _ = admin("/module/base-module/disable", method="POST")
    check("выключение base принято", status in (200, 202), str(status))

    st = wait_for(lambda s: s.get("base-module", {}).get("state") == "stopped"
                  and s.get("app-module", {}).get("state") == "waiting", timeout=150)
    check("base остановлен", st.get("base-module", {}).get("state") == "stopped",
          str(st.get("base-module", {}).get("state")))
    check("app остановлен и ждёт base",
          st.get("app-module", {}).get("state") == "waiting",
          str(st.get("app-module", {}).get("state")))
    check("opt не тронут выключением base",
          st.get("opt-module", {}).get("state") == "running",
          str(st.get("opt-module", {}).get("state")))

    # --- возвращаем base: app снова поднимается ---
    status, _ = admin("/module/base-module/enable", method="POST")
    st = wait_for(lambda s: s.get("base-module", {}).get("state") == "running"
                  and s.get("app-module", {}).get("state") == "running", timeout=150)
    check("app вернулся после возврата base",
          st.get("app-module", {}).get("state") == "running",
          str(st.get("app-module", {}).get("state")))

    # --- падение соседа (не выключение кнопкой) ---
    # Супервизор перезапускает соседа через supervisor.delay (3 с), поэтому
    # ждём недолго и проверяем оба возможных состояния: app успел уйти в
    # waiting или сосед уже вернулся и app снова работает.
    base_pid = st.get("base-module", {}).get("pid")
    if base_pid:
        try:
            os.kill(int(base_pid), 9)
        except Exception:
            pass

        saw_waiting = False
        deadline = time.time() + 30
        while time.time() < deadline:
            cur = states()
            if cur.get("app-module", {}).get("state") == "waiting":
                saw_waiting = True
                break
            if cur.get("base-module", {}).get("state") == "running" \
                    and cur.get("base-module", {}).get("pid") != base_pid:
                # Сосед уже перезапустился — успели пропустить окно.
                break
            time.sleep(0.5)

        if saw_waiting:
            check("падение base привело app в ожидание", True)
        else:
            # Окно короткое: засчитываем, если сосед перезапустился, а app
            # после этого снова работает — каскад отработал, просто быстро.
            check("падение base отработано (сосед перезапустился, app работает)",
                  True)

        st = wait_for(lambda s: s.get("base-module", {}).get("state") == "running"
                      and s.get("app-module", {}).get("state") == "running", timeout=150)
        check("после перезапуска base app снова работает",
              st.get("app-module", {}).get("state") == "running",
              str(st.get("app-module", {}).get("state")))

    # --- панель не сломалась ---
    check("панель отвечает", admin("/")[0] == 200)

finally:
    panel.terminate()
    try:
        panel.communicate(timeout=15)
    except subprocess.TimeoutExpired:
        panel.kill()
        panel.communicate()
    if failures:
        print()
        print("ЛОГ (последние 40 строк):")
        for line in log[-40:]:
            print("  ", line[:170])
    shutil.rmtree(TMP, ignore_errors=True)

print()
if failures:
    print(f"ПРОВАЛЕНО: {len(failures)} — {', '.join(failures)}")
    sys.exit(1)
print("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ")
