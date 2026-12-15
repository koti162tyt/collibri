"""
Панель раннера. Одна страница / со статусом сервиса и управлением.

Модули объявляются ТОЛЬКО в conf.yaml (git-ссылки) и работают одновременно:
у каждого свой процесс и свой супервизор. Панель показывает состояние,
включает, выключает и перезапускает отдельные модули — на ходу, не трогая
ни панель, ни соседние модули.

Роли панели — env ADMIN_TOKEN_OWNER / ADMIN_TOKEN_ADMIN / ADMIN_TOKEN_JUNIOR.
"""

import html as html_escape
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import yaml
from flask import Flask, Response, jsonify, request

from core import config as core_config
from core import link as core_link
from core import modules as core_modules
from core import proxy as core_proxy
from core import ui as ui_mod
from core.manager import ModuleManager

from status_registry import (
    append_log,
    mark_clean_exit,
    mark_crashed,
    mark_permanently_failed,
    mark_started,
    reset as registry_reset,
    snapshot,
    update_service_override,
)

try:
    from waitress import serve as waitress_serve
except ImportError:
    waitress_serve = None


# ============================================================
# НАСТРОЙКИ
# ============================================================
CONF_FILE = core_config.CONF_FILE
PROMPT_FILE = core_config.ROOT / "system_prompt.txt"

SERVER = core_config.server_config()
PORT = SERVER["port"]
HOST = SERVER["host"]
SELF_URL = SERVER["self_url"]
PING_INTERVAL = SERVER["self_ping_seconds"]

SUPERVISOR = core_config.supervisor_config()

# Кириллица в логах не должна зависеть от кодовой страницы консоли.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

app = Flask(__name__)

_stop = threading.Event()
_sync_lock = threading.Lock()
_sync_state = {
    "running": False,
    "started": None,
    "finished": None,
    "seconds": None,
    "results": [],
    "error": None,
}

# Индекс в status_registry соответствует порядку объявления в conf.yaml.
_index_cache: dict[str, int] = {}


def _index_of(key: str) -> int:
    return _index_cache.get(key, 0)


def _module_log(key: str, stream: str, line: str) -> None:
    index = _index_of(key)
    append_log(index, stream, line)


manager = ModuleManager(
    stop_event=_stop,
    supervisor=SUPERVISOR,
    on_log=_module_log,
    index_of=_index_of,
)

# Шина взаимодействия модулей: события, общее состояние, вызовы соседей.
# Состояние кладём рядом с каталогом клонов, чтобы не попадало в git.
link_bus = core_link.LinkBus(
    state_path=core_config.MODULES_DIR.parent / "link-state.json"
)


# ============================================================
# РОЛИ И ПРАВА (из env)
# ============================================================
ROLE_PERMISSIONS = {
    "owner": frozenset({"view", "prompt", "restart_bot", "restart_all", "sync", "toggle"}),
    "admin": frozenset({"view", "prompt", "restart_bot", "sync", "toggle"}),
    "junior": frozenset({"view"}),
}

ENV_TO_ROLE = {
    "ADMIN_TOKEN_OWNER": "owner",
    "ADMIN_TOKEN_ADMIN": "admin",
    "ADMIN_TOKEN_JUNIOR": "junior",
    "ADMIN_TOKEN": "owner",  # обратная совместимость со старой переменной
}


def _load_admins() -> dict:
    """{token: role}. Читает env на каждый вызов. Пустые пропускает."""
    result = {}
    for env_name, role in ENV_TO_ROLE.items():
        token = (os.getenv(env_name) or "").strip()
        if not token:
            continue
        if token in result:
            continue
        result[token] = role
    return result


def _get_role() -> str | None:
    token = request.cookies.get("admin_token") or request.args.get("token")
    if not token:
        return None
    return _load_admins().get(token)


def _has_perm(perm: str) -> bool:
    role = _get_role()
    if not role:
        return False
    return perm in ROLE_PERMISSIONS.get(role, frozenset())


# ============================================================
# UI-КОНФИГ ИЗ YAML
# ============================================================
UI_DEFAULTS = {
    "title": "Collibri",
    "subtitle": "Ядро для запуска спец модулей с веб-панелью управления",
    "theme": "dark",
    "accent_color": "#f63b3b",
    "sections": {
        "status": True,
        "controls": True,
        "module": True,
        "prompt": True,
        "footer": True,
    },
    "labels": {
        "controls_heading": "⚙️ Управление",
        "restart_bot": "🔄 Перезапустить все модули",
        "hard_restart": "☠️ Жёсткий рестарт панели",
        "module_heading": "🎛️ Модули",
        "module_sync": "🔄 Синхронизировать",
        "module_enable_all": "▶ Включить все",
        "module_hint": "Список берётся из conf.yaml. Включение и выключение применяется сразу, без перезапуска панели.",
        "prompt_heading": "📝 Системный промпт",
        "save_prompt": "💾 Сохранить промпт",
        "prompt_hint": "Файл: system_prompt.txt. Изменения применяются со следующего сообщения.",
        "login_heading": "Collibri",
        "login_hint": "Введи токен доступа",
        "login_button": "Войти",
    },
    "footer": {
        "copyright": "",
        "links": [],
    },
}


def _load_ui() -> dict:
    """Читает conf.yaml на каждый вызов. Битый/отсутствующий — дефолты."""
    ui = {
        "sections": dict(UI_DEFAULTS["sections"]),
        "labels": dict(UI_DEFAULTS["labels"]),
        "footer": {
            "copyright": UI_DEFAULTS["footer"]["copyright"],
            "links": list(UI_DEFAULTS["footer"]["links"]),
        },
    }
    for k in ("title", "subtitle", "theme", "accent_color"):
        ui[k] = UI_DEFAULTS[k]

    try:
        with CONF_FILE.open("r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
    except (FileNotFoundError, yaml.YAMLError) as e:
        print(f"[ui] conf.yaml не прочитан: {e} — беру дефолты", flush=True)
        return ui

    src = cfg.get("ui") or {}
    if not isinstance(src, dict):
        return ui

    for key in ("title", "subtitle", "theme", "accent_color"):
        if isinstance(src.get(key), str):
            ui[key] = src[key]

    if isinstance(src.get("sections"), dict):
        for k, v in src["sections"].items():
            if isinstance(v, bool):
                ui["sections"][k] = v

    if isinstance(src.get("labels"), dict):
        for k, v in src["labels"].items():
            if isinstance(v, str):
                ui["labels"][k] = v

    if isinstance(src.get("footer"), dict):
        if isinstance(src["footer"].get("copyright"), str):
            ui["footer"]["copyright"] = src["footer"]["copyright"]
        if isinstance(src["footer"].get("links"), list):
            ui["footer"]["links"] = [
                lk for lk in src["footer"]["links"]
                if isinstance(lk, dict) and lk.get("label") and lk.get("url")
            ]

    return ui


def _hex_shift(hex_color: str, delta: int) -> str:
    """Сдвигает hex на delta (может быть отрицательным). Для --primary-dark."""
    h = hex_color.lstrip("#")
    if len(h) != 6:
        return hex_color
    try:
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except ValueError:
        return hex_color
    r = max(0, min(255, r + delta))
    g = max(0, min(255, g + delta))
    b = max(0, min(255, b + delta))
    return f"#{r:02x}{g:02x}{b:02x}"


# ============================================================
# МОДУЛИ
# ============================================================
def _module_rows() -> list[dict]:
    """Состояние каждого объявленного модуля для панели."""
    try:
        specs = core_config.module_specs()
    except core_config.ConfigError as e:
        return [{"error": str(e)}]

    live = manager.snapshot()
    rows = []
    for spec in specs:
        directory = core_modules.module_dir(spec)
        rt = live.get(spec.key) or {}
        uptime = rt.get("uptime", 0) or 0
        row = {
            "key": spec.key,
            "source": core_modules.normalize_repo_url(spec.location) if spec.is_git else spec.location,
            "kind": "git" if spec.is_git else "path",
            "present": directory.is_dir(),
            "enabled": spec.enabled,
            "state": rt.get("state", "stopped"),
            "pid": rt.get("pid"),
            "uptime": uptime,
            "uptime_text": _fmt_uptime(uptime),
            "restarts": rt.get("restarts", 0),
            "name": spec.name or spec.key,
            "entry": None,
            "error": rt.get("last_error"),
            "deps": rt.get("deps"),
            "missing_env": rt.get("missing_env") or [],
            "env_declared": rt.get("env_declared") or [],
            "local_revision": rt.get("local_revision"),
            "remote_revision": rt.get("remote_revision"),
            "update_available": rt.get("update_available", False),
            "web": rt.get("web", False),
            "web_path": rt.get("web_path") or "",
            "public": rt.get("public", False),
            "requires": rt.get("requires") or [],
            "recommends": rt.get("recommends") or [],
            "missing_requires": rt.get("missing_requires") or [],
            "missing_recommends": rt.get("missing_recommends") or [],
            "web_port": core_modules.local_port(spec.key),
            "cloned": (directory / ".git").is_dir(),
        }
        if row["present"]:
            try:
                entry, manifest = core_modules.find_entry(spec)
                row["entry"] = Path(entry).name
                if not spec.name and isinstance(manifest.get("name"), str):
                    row["name"] = manifest["name"] or spec.key
                # Что модуль просит у окружения — показываем в панели.
                report = core_modules.requirements_report(manifest)
                row["env_declared"] = report["declared"]
                if not row["missing_env"]:
                    row["missing_env"] = report["missing"]
            except core_modules.ModuleError as e:
                row["error"] = str(e)
        rows.append(row)
    return rows


def _fmt_uptime(seconds: float) -> str:
    total = int(seconds or 0)
    if total < 60:
        return f"{total} с"
    minutes = total // 60
    if minutes < 60:
        return f"{minutes} мин {total % 60} с"
    hours = minutes // 60
    return f"{hours} ч {minutes % 60} мин"


# ============================================================
# SELF-PING
# ============================================================
def _self_ping():
    if not SELF_URL or PING_INTERVAL <= 0:
        print("[ping] RENDER_EXTERNAL_URL/SELF_URL не задан — self-ping выключен", flush=True)
        return

    url = SELF_URL.rstrip("/") + "/health"
    print(f"[ping] старт: {url} каждые {PING_INTERVAL}s", flush=True)

    while not _stop.is_set():
        if _stop.wait(timeout=PING_INTERVAL):
            return
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "runner-self-ping"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                print(f"[ping] {url} → {resp.status}", flush=True)
        except urllib.error.HTTPError as e:
            print(f"[ping] {url} → HTTP {e.code}", flush=True)
        except Exception as e:
            print(f"[ping] {url} → ошибка: {e}", flush=True)


# ============================================================
# HTML
# ============================================================
def _read_prompt() -> str:
    try:
        return PROMPT_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _footer_html(ui: dict, sections: dict) -> str:
    if not sections.get("footer"):
        return ""
    parts = []
    copyright_text = (ui["footer"].get("copyright") or "").strip()
    if copyright_text:
        parts.append(ui_mod.esc(copyright_text))
    for link in ui["footer"].get("links") or []:
        parts.append(
            f'<a href="{ui_mod.esc(link["url"])}">{ui_mod.esc(link["label"])}</a>'
        )
    return " · ".join(parts)


def _build_admin_html() -> str:
    ui = _load_ui()
    labels = ui["labels"]
    sections = dict(ui["sections"])

    # Скрываем секции по правам текущей роли
    if not _has_perm("prompt"):
        sections["prompt"] = False
    if not _has_perm("restart_bot") and not _has_perm("restart_all"):
        sections["controls"] = False
    if not _has_perm("toggle"):
        sections["module"] = False

    rows = _module_rows()
    running = sum(1 for r in rows if r.get("state") == "running")
    total = len([r for r in rows if "key" in r])

    source = core_config.enabled_state_source()
    source_note = {
        "env-all": "MODULES_ENABLED=all — включены все",
        "env": "MODULES_ENABLED",
    }.get(source, "conf.yaml")

    role = _get_role() or "?"
    blocks = []

    blocks.append(f"""
      <div class="badge-row">
        <span>
          Роль: <b>{ui_mod.esc(role)}</b>
          &nbsp;·&nbsp; Работает: <b>{running} / {total}</b>
          &nbsp;·&nbsp; Набор: <b>{ui_mod.esc(source_note)}</b>
        </span>
        <button type="button" class="btn-danger"
                onclick="fetch('/logout',{{method:'POST'}}).then(()=>location.reload())">
          🚪 Выйти
        </button>
      </div>
    """)

    if sections.get("controls"):
        blocks.append(f"""
        <h2>{ui_mod.esc(labels['controls_heading'])}</h2>
        <div class="toolbar">
          <button type="button" class="btn-primary" onclick="restartAll()">
            {ui_mod.esc(labels['restart_bot'])}
          </button>
          <button type="button" class="btn-danger" onclick="hardRestart()">
            {ui_mod.esc(labels['hard_restart'])}
          </button>
        </div>
        """)

    if sections.get("module"):
        toolbar = []
        if _has_perm("toggle") and any(not r.get("enabled") for r in rows if "key" in r):
            toolbar.append(
                f'<button type="button" class="btn-primary" onclick="moduleAll()">'
                f'{ui_mod.esc(labels.get("module_enable_all", "▶ Включить все"))}</button>'
            )
        if _has_perm("sync"):
            toolbar.append(
                f'<button type="button" onclick="syncModules()">'
                f'{ui_mod.esc(labels.get("module_sync", "🔄 Синхронизировать"))}</button>'
            )
        if _has_perm("view") and any(r.get("local_revision") for r in rows if "key" in r):
            toolbar.append(
                f'<button type="button" onclick="checkUpdates()">'
                f'{ui_mod.esc(labels.get("module_check_updates", "🔍 Проверить обновления"))}</button>'
            )
        if _has_perm("restart_bot") and any(r.get("update_available") for r in rows if "key" in r):
            toolbar.append(
                f'<button type="button" class="btn-warn" onclick="applyUpdates()">'
                f'{ui_mod.esc(labels.get("module_apply_updates", "⬇ Обновить все"))}</button>'
            )

        blocks.append(f"""
        <h2>{ui_mod.esc(labels['module_heading'])}</h2>
        <div class="toolbar">{''.join(toolbar)}</div>
        {ui_mod.modules_table(rows)}
        <p class="hint">{ui_mod.esc(labels['module_hint'])}</p>
        <p class="warn-text">
          На бесплатном хостинге диск сбрасывается при деплое и засыпании:
          клоны и зависимости модулей ставятся заново, а набор включённых
          модулей берётся из переменной окружения MODULES_ENABLED.
        </p>
        """)

    if sections.get("prompt"):
        prompt_value = _read_prompt() or "— пусто, модуль использует встроенный дефолт —"
        blocks.append(f"""
        <h2>{ui_mod.esc(labels['prompt_heading'])}</h2>
        <div class="card">
          <form method="POST" action="/prompt">
            <textarea name="prompt">{ui_mod.esc(prompt_value)}</textarea>
            <div style="margin-top:12px">
              <button type="submit" class="btn-primary">
                {ui_mod.esc(labels['save_prompt'])}
              </button>
            </div>
          </form>
          <p class="hint">{ui_mod.esc(labels['prompt_hint'])}</p>
        </div>
        """)

    return ui_mod.page(
        title=ui["title"],
        subtitle=ui["subtitle"],
        body="".join(blocks),
        theme=ui["theme"] if ui["theme"] in ("dark", "light", "auto") else "dark",
        footer_html=_footer_html(ui, sections),
    )


def _login_page(err: str = "") -> str:
    ui = _load_ui()
    labels = ui["labels"]
    return ui_mod.login_page(
        title=ui["title"],
        heading=labels["login_heading"],
        hint=labels["login_hint"],
        button=labels["login_button"],
        error=err,
    )


# ============================================================
# РОУТЫ
# ============================================================
@app.route("/health")
def health():
    return jsonify({"status": "ok", "modules": manager.running_keys()})


@app.route("/")
def index():
    if not _load_admins():
        return Response(
            "<h1 style='font-family:sans-serif;text-align:center;margin-top:4rem'>"
            "Ни одного ADMIN_TOKEN_* не задано в env</h1>",
            status=503,
        )
    if not _has_perm("view"):
        return Response(_login_page(), mimetype="text/html")
    return Response(_build_admin_html(), mimetype="text/html")


@app.route("/login", methods=["POST"])
def login():
    token = (request.form.get("token") or "").strip()
    admins = _load_admins()
    if token and token in admins:
        resp = Response(status=302)
        resp.headers["Location"] = "/"
        resp.set_cookie("admin_token", token, httponly=True, samesite="Strict")
        return resp
    return Response(_login_page("Неверный токен"), status=403, mimetype="text/html")


@app.route("/logout", methods=["POST"])
def logout():
    resp = Response(status=302)
    resp.headers["Location"] = "/"
    resp.delete_cookie("admin_token")
    return resp


@app.route("/api/status.json")
def api_status_json():
    """Тот же список, что и в панели, плюс сводка: совместимость со старым API."""
    if not _has_perm("view"):
        return jsonify({"error": "forbidden"}), 403

    rows = _module_rows()
    running = [r for r in rows if r.get("state") == "running"]
    return jsonify({
        "status": "ok",
        "poll_seconds": 5,
        "summary": {
            "total": len([r for r in rows if "key" in r]),
            "running": len(running),
        },
        "modules": rows,
    })


@app.route("/m/<key>/", defaults={"subpath": ""},
           methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
@app.route("/m/<key>/<path:subpath>",
           methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
def module_proxy(key: str, subpath: str):
    """Проксирует запрос веб-интерфейсу модуля на его локальный порт.

    Модули не занимают внешний порт: единственный вход — эта панель.

    Модуль с `public: true` в манифесте доступен без админского токена:
    так ходят внешние клиенты со своей авторизацией — OpenAI-совместимые
    шлюзы, вебхуки. Остальные модули закрыты токеном панели.
    """
    # Сначала проверяем, что модуль объявлен: это нужно и для публичных.
    try:
        declared = {spec.key: spec for spec in core_config.module_specs()}
    except core_config.ConfigError as e:
        return Response(str(e), status=500, mimetype="text/plain")

    spec = declared.get(key)
    if spec is None:
        return Response(
            f"Модуль {key!r} не объявлен в conf.yaml",
            status=404,
            mimetype="text/plain",
        )

    # Публичность берём из манифеста модуля.
    public = False
    try:
        manifest = core_modules.read_manifest(core_modules.module_dir(spec))
        public = bool(manifest.get("public"))
    except core_modules.ModuleError:
        public = False

    if not public and not _has_perm("view"):
        return jsonify({"error": "forbidden"}), 403

    port = core_modules.local_port(key)
    if port is None:
        # Порты хранятся в файле и переживают перезапуск панели; если модулю
        # его ещё не выдавали, выделяем сейчас — это безопасно.
        port = core_modules.reserve_local_port(key)

    # force_stream=True: ответ всегда отдаётся потоком. Для обычных страниц
    # это одно и то же, а для LLM-стримов и больших файлов — единственный
    # способ не буферизовать всё тело в памяти панели.
    return core_proxy.proxy_request(port, subpath, force_stream=True)


# ============================================================
# ШИНА ВЗАИМОДЕЙСТВИЯ МОДУЛЕЙ
# ============================================================
def _link_auth_failed() -> Response | None:
    """Проверяет внутренний токен модуля. None — доступ разрешён."""
    token = request.headers.get("X-Panel-Token") or request.args.get("panel_token")
    if core_link.check_token(token):
        return None
    if _has_perm("view"):
        # Админ панели тоже может смотреть шину — удобно для отладки.
        return None
    return jsonify({"error": "forbidden: нужен X-Panel-Token"}), 403


def _link_source() -> str:
    """Ключ модуля, от имени которого пришёл запрос."""
    return (request.headers.get("X-Panel-Module") or request.args.get("from") or "").strip()


@app.route("/link/peers")
def link_peers():
    """Реестр модулей для обнаружения: кто есть и где его интерфейс."""
    denied = _link_auth_failed()
    if denied is not None:
        return denied

    rows = _module_rows()
    peers = []
    for row in rows:
        if "key" not in row:
            continue
        peers.append({
            "key": row["key"],
            "name": row.get("name") or row["key"],
            "description": row.get("description") or "",
            "state": row.get("state"),
            "web": bool(row.get("web")),
            "web_path": row.get("web_path") or "",
            "call_path": f"/link/call/{row['key']}",
        })

    return jsonify({"peers": peers, "count": len(peers)})


@app.route("/link/call/<key>/", defaults={"subpath": ""},
           methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
@app.route("/link/call/<key>/<path:subpath>",
           methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
def link_call(key: str, subpath: str):
    """Вызов соседнего модуля через панель.

    Модуль A не знает порт модуля B: он зовёт панель, а панель
    переправляет запрос на локальный порт B.
    """
    denied = _link_auth_failed()
    if denied is not None:
        return denied

    try:
        declared = {spec.key: spec for spec in core_config.module_specs()}
    except core_config.ConfigError as e:
        return jsonify({"error": str(e)}), 500

    if key not in declared:
        return jsonify({"error": f"нет модуля {key!r}"}), 404

    # Модуль без web: true порт не получает и обслуживать нечего.
    spec = declared[key]
    try:
        manifest = core_modules.read_manifest(core_modules.module_dir(spec))
    except core_modules.ModuleError as e:
        return jsonify({"error": str(e)}), 500

    if not manifest.get("web"):
        return jsonify({
            "error": f"модуль {key!r} не объявляет веб-интерфейс "
                     "(в его module.yaml нужен web: true)"
        }), 409

    port = core_modules.local_port(key)
    if port is None:
        # Порт закрепляется за модулем заранее, поэтому его можно выдать и
        # до первого старта соседа: прокси вернёт понятную ошибку, если
        # модуль ещё не слушает.
        port = core_modules.reserve_local_port(key)

    source = _link_source()
    if source and source != key:
        print(f"[link] {source} → {key}/{subpath}", flush=True)

    # Межмодульные вызовы тоже стримятся: сосед может отдавать SSE.
    return core_proxy.proxy_request(port, subpath, force_stream=True)


@app.route("/link/events", methods=["POST"])
def link_events_publish():
    """Публикует событие в шину."""
    denied = _link_auth_failed()
    if denied is not None:
        return denied

    data = request.get_json(silent=True) or {}
    topic = str(data.get("topic") or "").strip()
    if not topic:
        return jsonify({"error": "нужен topic"}), 400

    try:
        event = link_bus.events.publish(
            topic,
            data.get("payload"),
            source=_link_source() or data.get("source"),
        )
    except core_link.LinkError as e:
        return jsonify({"error": str(e)}), 400

    return jsonify({"published": event}), 201


@app.route("/link/events")
def link_events_read():
    """Забирает события новее курсора."""
    denied = _link_auth_failed()
    if denied is not None:
        return denied

    try:
        cursor = int(request.args.get("since") or 0)
    except ValueError:
        cursor = 0

    topics_raw = (request.args.get("topics") or "").strip()
    topics = [t.strip() for t in topics_raw.split(",") if t.strip()] or None

    try:
        limit = max(1, min(500, int(request.args.get("limit") or 100)))
    except ValueError:
        limit = 100

    return jsonify(link_bus.events.since(cursor, topics=topics, limit=limit))


@app.route("/link/state")
@app.route("/link/state/<namespace>", defaults={"key": None})
@app.route("/link/state/<namespace>/<key>")
def link_state_get(namespace: str | None = None, key: str | None = None):
    """Читает общее состояние: всё, неймспейс или конкретный ключ."""
    denied = _link_auth_failed()
    if denied is not None:
        return denied

    if namespace is None:
        return jsonify({"namespaces": link_bus.state.namespaces()})

    try:
        value = link_bus.state.get(namespace, key)
    except core_link.LinkError as e:
        return jsonify({"error": str(e)}), 404

    return jsonify({"namespace": namespace, "key": key, "value": value})


@app.route("/link/state/<namespace>/<key>", methods=["PUT", "POST"])
def link_state_put(namespace: str, key: str):
    """Пишет значение в общее состояние."""
    denied = _link_auth_failed()
    if denied is not None:
        return denied

    data = request.get_json(silent=True)
    if data is None:
        return jsonify({"error": "нужно JSON-тело со значением"}), 400

    value = data.get("value") if isinstance(data, dict) and "value" in data else data

    try:
        saved = link_bus.state.put(namespace, key, value)
    except core_link.LinkError as e:
        return jsonify({"error": str(e)}), 413

    return jsonify(saved)


@app.route("/link/state/<namespace>", methods=["DELETE"],
           defaults={"key": None})
@app.route("/link/state/<namespace>/<key>", methods=["DELETE"])
def link_state_delete(namespace: str, key: str | None):
    """Удаляет ключ или весь неймспейс."""
    denied = _link_auth_failed()
    if denied is not None:
        return denied

    removed = link_bus.state.delete(namespace, key)
    return jsonify({"removed": removed}), (200 if removed else 404)


@app.route("/link/summary")
def link_summary():
    """Сводка шины: события и имена состояния."""
    denied = _link_auth_failed()
    if denied is not None:
        return denied
    return jsonify(link_bus.summary())


@app.route("/api/logs.json")
def api_logs_json():
    """Последние строки логов модулей по ключу."""
    if not _has_perm("view"):
        return jsonify({"error": "forbidden"}), 403

    key = (request.args.get("key") or "").strip()
    lines_raw = request.args.get("lines") or "100"
    try:
        limit = max(1, min(500, int(lines_raw)))
    except ValueError:
        limit = 100

    index = _index_of(key)

    data = snapshot(admin=True, timezone="auto", time_format="24h")
    services = data.get("services") or []
    entry = services[index] if 0 <= index < len(services) else {}
    log = entry.get("log") or []

    return jsonify({"key": key, "lines": log[-limit:]})


@app.route("/api/modules.json")
def api_modules_json():
    """Состояние модулей для автообновления страницы без перезагрузки."""
    if not _has_perm("view"):
        return jsonify({"error": "forbidden"}), 403
    return jsonify({"modules": _module_rows()})


@app.route("/prompt", methods=["POST"])
def save_prompt():
    if not _has_perm("prompt"):
        return Response("forbidden", status=403)
    text = (request.form.get("prompt") or "").strip()
    if text and not text.startswith("—"):
        PROMPT_FILE.write_text(text, encoding="utf-8")
    return Response(status=302, headers={"Location": "/"})


@app.route("/restart-bot", methods=["POST"])
def restart_bot_route():
    """Перезапускает все включённые модули. Панель продолжает работу."""
    if not _has_perm("restart_bot"):
        return jsonify({"error": "forbidden"}), 403

    def worker():
        manager.stop_all()
        manager.reconcile()

    threading.Thread(target=worker, daemon=True).start()
    return jsonify({"status": "restarting", "modules": manager.running_keys()})


@app.route("/restart-all", methods=["POST"])
def restart_all_route():
    if not _has_perm("restart_all"):
        return jsonify({"error": "forbidden"}), 403
    threading.Timer(1.0, lambda: os._exit(0)).start()
    return jsonify({"status": "dying"})


@app.route("/modules/enable-all", methods=["POST"])
def modules_enable_all_route():
    """Включает все объявленные модули одним действием."""
    if not _has_perm("toggle"):
        return jsonify({"error": "forbidden"}), 403

    try:
        specs = core_config.module_specs()
    except core_config.ConfigError as e:
        return jsonify({"error": str(e)}), 500

    if not specs:
        return jsonify({"status": "empty", "modules": []})

    keys = [spec.key for spec in specs]
    try:
        core_config.save_enabled(keys)
    except (core_config.ConfigError, OSError) as e:
        return jsonify({"error": f"не удалось записать conf.yaml: {e}"}), 500

    started = []
    for spec in core_config.module_specs():
        threading.Thread(target=manager.start_module, args=(spec,), daemon=True).start()
        started.append(spec.key)

    print(f"[main] enable-all: {', '.join(started)}", flush=True)
    return jsonify({"status": "enabling", "modules": started})


@app.route("/module/<key>/enable", methods=["POST"])
def module_enable_route(key: str):
    """Включает модуль на ходу: правка conf.yaml + запуск процесса."""
    if not _has_perm("toggle"):
        return jsonify({"error": "forbidden"}), 403

    try:
        specs = core_config.module_specs()
    except core_config.ConfigError as e:
        return jsonify({"error": str(e)}), 500

    if key not in [spec.key for spec in specs]:
        return jsonify({"error": f"unknown module: {key!r}"}), 404

    enabled = [spec.key for spec in specs if spec.enabled or spec.key == key]
    try:
        core_config.save_enabled(enabled)
    except (core_config.ConfigError, OSError) as e:
        return jsonify({"error": f"не удалось записать conf.yaml: {e}"}), 500

    spec = next(spec for spec in core_config.module_specs() if spec.key == key)
    threading.Thread(target=manager.start_module, args=(spec,), daemon=True).start()
    return jsonify({"status": "enabling", "module": key})


@app.route("/module/<key>/disable", methods=["POST"])
def module_disable_route(key: str):
    """Выключает модуль на ходу: процесс гасится, остальные работают."""
    if not _has_perm("toggle"):
        return jsonify({"error": "forbidden"}), 403

    try:
        specs = core_config.module_specs()
    except core_config.ConfigError as e:
        return jsonify({"error": str(e)}), 500

    if key not in [spec.key for spec in specs]:
        return jsonify({"error": f"unknown module: {key!r}"}), 404

    enabled = [spec.key for spec in specs if spec.enabled and spec.key != key]
    try:
        core_config.save_enabled(enabled)
    except (core_config.ConfigError, OSError) as e:
        return jsonify({"error": f"не удалось записать conf.yaml: {e}"}), 500

    threading.Thread(target=manager.stop_module, args=(key,), daemon=True).start()
    return jsonify({"status": "disabling", "module": key})


@app.route("/module/<key>/restart", methods=["POST"])
def module_restart_route(key: str):
    """Горячий перезапуск одного модуля: панель и соседи не трогаются."""
    if not _has_perm("restart_bot"):
        return jsonify({"error": "forbidden"}), 403

    try:
        specs = core_config.module_specs()
    except core_config.ConfigError as e:
        return jsonify({"error": str(e)}), 500

    if key not in [spec.key for spec in specs]:
        return jsonify({"error": f"unknown module: {key!r}"}), 404

    threading.Thread(target=manager.restart_module, args=(key,), daemon=True).start()
    return jsonify({"status": "restarting", "module": key})


@app.route("/module/<key>/update", methods=["POST"])
def module_update_route(key: str):
    """Подтягивает обновление модуля и перезапускает, если коммит изменился."""
    if not _has_perm("restart_bot"):
        return jsonify({"error": "forbidden"}), 403

    try:
        specs = core_config.module_specs()
    except core_config.ConfigError as e:
        return jsonify({"error": str(e)}), 500

    if key not in [spec.key for spec in specs]:
        return jsonify({"error": f"unknown module: {key!r}"}), 404

    def worker():
        report = manager.update_module(key)
        if report.get("action"):
            print(f"[main] update {key}: {report['action']}", flush=True)

    threading.Thread(target=worker, daemon=True).start()
    return jsonify({"status": "updating", "module": key})


@app.route("/modules/check-updates", methods=["POST"])
def modules_check_updates_route():
    """Спрашивает git, есть ли обновления. Ничего не меняет."""
    if not _has_perm("view"):
        return jsonify({"error": "forbidden"}), 403

    results = manager.check_updates()
    return jsonify({
        "modules": results,
        "available": [r["key"] for r in results if r.get("available")],
    })


@app.route("/modules/apply-updates", methods=["POST"])
def modules_apply_updates_route():
    """Подтягивает все доступные обновления и перезапускает изменённые."""
    if not _has_perm("restart_bot"):
        return jsonify({"error": "forbidden"}), 403

    def worker():
        reports = manager.apply_updates()
        changed = [r["key"] for r in reports if r.get("changed")]
        print(f"[main] apply-updates: обновлено {len(changed)}", flush=True)

    threading.Thread(target=worker, daemon=True).start()
    return jsonify({"status": "updating"})


@app.route("/sync-modules", methods=["POST"])
def sync_modules_route():
    """Клонирует/обновляет репозитории из conf.yaml в фоне.

    git может отвечать десятки секунд, поэтому HTTP-ответ отдаётся сразу:
    панель не должна держать запрос открытым. Состояние — в /sync-status.
    """
    if not _has_perm("sync"):
        return jsonify({"error": "forbidden"}), 403

    try:
        specs = core_config.module_specs()
    except core_config.ConfigError as e:
        return jsonify({"error": str(e)}), 500

    with _sync_lock:
        if _sync_state["running"]:
            return jsonify({"status": "busy", **_sync_state}), 409
        _sync_state.update(
            running=True, started=time.time(), finished=None,
            seconds=None, results=[], error=None,
        )
        keys = [spec.key for spec in specs]

    def worker(items):
        results = []
        started = time.monotonic()
        for spec in items:
            item_started = time.monotonic()
            try:
                result = core_modules.sync(spec)
            except core_modules.ModuleError as e:
                result = {"key": spec.key, "error": str(e)}
            result["seconds"] = round(time.monotonic() - item_started, 2)
            results.append(result)
            print(f"[main] sync {spec.key}: {result.get('action') or result.get('error')}", flush=True)
        with _sync_lock:
            _sync_state.update(
                running=False,
                finished=time.time(),
                seconds=round(time.monotonic() - started, 2),
                results=results,
            )

    threading.Thread(target=worker, args=(list(specs),), daemon=True).start()
    return jsonify({"status": "started", "modules": keys}), 202


@app.route("/sync-status")
def sync_status_route():
    if not _has_perm("view"):
        return jsonify({"error": "forbidden"}), 403
    with _sync_lock:
        return jsonify(dict(_sync_state))


# ============================================================
# ЗАПУСК
# ============================================================
def _shutdown(signum, frame):
    print(f"[main] сигнал {signum}, останавливаюсь", flush=True)
    _stop.set()
    manager.stop_all(timeout=3.0)
    sys.exit(0)


def _registry_init(specs: list) -> None:
    """Регистрирует объявленные модули в status_registry по порядку."""
    configs, names = [], []
    for spec in specs:
        configs.append({"file": None, "module": spec.key, "args": [], "env": {}, "status": None})
        names.append(spec.name or spec.key)
    if not configs:
        return
    for index, spec in enumerate(specs):
        _index_cache[spec.key] = index
    registry_reset(
        configs,
        display_names=names,
        track_web_server=False,
        bot_status=[True] * len(configs),
    )
    for index, spec in enumerate(specs):
        update_service_override(spec.key, spec.name or spec.key, spec.description or "")


if __name__ == "__main__":
    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    # Free Render пересоздаёт диск: набор включённых модулей берём из env,
    # иначе после деплоя вернулось бы состояние из git-версии conf.yaml.
    try:
        applied = core_config.apply_enabled_env()
        if applied is not None:
            print(f"[main] MODULES_ENABLED применён: {', '.join(applied) or '—'}", flush=True)
    except core_config.ConfigError as e:
        print(f"[main] MODULES_ENABLED: {e}", flush=True)

    try:
        specs = core_config.module_specs()
    except core_config.ConfigError as e:
        print(f"[main] conf.yaml: {e}", flush=True)
        specs = []

    if specs:
        print(f"[main] объявлено модулей: {len(specs)} "
              f"(включено {len([s for s in specs if s.enabled])})", flush=True)
        _registry_init(specs)
    else:
        print("[main] в conf.yaml нет объявленных модулей", flush=True)

    threading.Thread(target=_self_ping, daemon=True).start()

    # Менеджер сам поднимает включённые модули и следит за conf.yaml.
    manager.start_reconciler()

    # Проверка обновлений в git: фоном, чтобы панель не ждала сеть.
    # MODULES_AUTOUPDATE=1 — подтягивать найденное сразу, без кнопки.
    auto_update = core_config.auto_update()
    update_interval = core_config.update_interval()
    if update_interval > 0:
        manager.start_updater(interval=update_interval, auto_apply=auto_update)
        mode = "автоматически" if auto_update else "по кнопке"
        print(
            f"[main] проверка обновлений каждые {int(update_interval)} с ({mode})",
            flush=True,
        )
    else:
        print("[main] проверка обновлений выключена", flush=True)

    if waitress_serve is not None:
        print(f"[main] waitress на порту {PORT}", flush=True)
        waitress_serve(app, host=HOST, port=PORT, threads=8)
    else:
        print(f"[main] flask dev-server на порту {PORT}", flush=True)
        app.run(host=HOST, port=PORT, threaded=True)
