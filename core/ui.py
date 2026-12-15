"""
Страница панели: шапка, список модулей, управление, промпт, футер.

Шаблоны собираются здесь, а не во внешнем пакете: панель показывает ровно
то, что знает менеджер — все объявленные модули с их состоянием, PID,
аптаймом, рестартами и зависимостями.
"""

from __future__ import annotations

import html as html_escape

# ============================================================
# СТИЛИ
# ============================================================
CSS = """
:root {
  --primary-color: #f63b3b;
  --primary-dark: #e02f2f;
  --danger-color: #dc2626;
  --ok-color: #16a34a;
  --warn-color: #d97706;
  --bg: #0b1220;
  --card: #16202f;
  --line: #2d3b4e;
  --text: #e6edf3;
  --muted: #94a3b8;
}
[data-theme="light"] {
  --bg: #f8fafc;
  --card: #ffffff;
  --line: #e2e8f0;
  --text: #0f172a;
  --muted: #64748b;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 32px 20px 60px;
  background: var(--bg);
  color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  font-size: 15px;
  line-height: 1.5;
}
.container { max-width: 1080px; margin: 0 auto; }
header { margin-bottom: 28px; }
h1 { margin: 0 0 6px; font-size: 1.75rem; letter-spacing: -0.01em; }
.subtitle { margin: 0; color: var(--muted); font-size: 0.95rem; }
h2 {
  font-size: 1.15rem;
  margin: 34px 0 14px;
  padding-bottom: 8px;
  border-bottom: 1px solid var(--line);
}
.card {
  background: var(--card);
  border: 1px solid var(--line);
  border-radius: 12px;
  padding: 18px;
}
.badge-row {
  display: flex;
  gap: 14px;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  background: var(--card);
  border: 1px solid var(--line);
  border-radius: 10px;
  padding: 12px 16px;
  margin-bottom: 24px;
  font-size: 0.9rem;
  color: var(--muted);
}
.badge-row b { color: var(--primary-color); }
table { width: 100%; border-collapse: collapse; font-size: 0.9rem; }
th {
  text-align: left;
  font-size: 0.78rem;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--muted);
  padding: 10px 12px;
  border-bottom: 1px solid var(--line);
  font-weight: 600;
}
td { padding: 12px; border-bottom: 1px solid var(--line); vertical-align: top; }
tr:last-child td { border-bottom: none; }
code {
  font-family: "SFMono-Regular", Consolas, monospace;
  font-size: 0.86em;
  background: rgba(148, 163, 184, 0.12);
  padding: 2px 6px;
  border-radius: 4px;
}
.src { color: var(--muted); font-size: 0.82rem; word-break: break-all; }
.state { font-weight: 600; white-space: nowrap; }
.state-running { color: var(--ok-color); }
.state-starting, .state-restarting { color: var(--warn-color); }
.state-waiting { color: var(--warn-color); }
.state-failed { color: var(--danger-color); }
.state-stopped { color: var(--muted); }
.details { color: var(--muted); font-size: 0.82rem; }
.err { color: var(--danger-color); }
.env-list { margin-top: 6px; font-size: 0.78rem; display: flex; flex-wrap: wrap; gap: 4px 8px; }
.env-list span { white-space: nowrap; }
.env-ok { color: var(--ok-color); }
.env-missing { color: var(--danger-color); font-weight: 600; }
.rev-row { margin-top: 6px; font-size: 0.78rem; display: flex; gap: 8px; align-items: center; }
.rev { color: var(--muted); font-family: "SFMono-Regular", Consolas, monospace; }
.web-link { color: var(--primary-color); text-decoration: none; font-weight: 600; }
.web-link:hover { text-decoration: underline; }
.rev-new {
  color: var(--warn-color);
  font-weight: 600;
  border: 1px solid var(--warn-color);
  border-radius: 4px;
  padding: 0 5px;
}
button, .btn {
  font-family: inherit;
  font-size: 0.88rem;
  font-weight: 600;
  padding: 9px 16px;
  border-radius: 8px;
  border: 1px solid var(--line);
  background: var(--card);
  color: var(--text);
  cursor: pointer;
}
button:hover:not(:disabled) { border-color: var(--primary-color); }
button:disabled { opacity: 0.5; cursor: not-allowed; }
.btn-primary { background: var(--primary-color); color: #fff; border-color: transparent; }
.btn-danger { background: var(--danger-color); color: #fff; border-color: transparent; }
.btn-warn { background: var(--warn-color); color: #fff; border-color: transparent; }
.toolbar { display: flex; gap: 10px; flex-wrap: wrap; margin-bottom: 18px; }
.icon-btn { padding: 9px 11px; }
.empty { color: var(--muted); font-size: 0.9rem; }
textarea {
  width: 100%;
  min-height: 200px;
  padding: 14px;
  border-radius: 10px;
  border: 1px solid var(--line);
  background: var(--bg);
  color: var(--text);
  font-family: "SFMono-Regular", Consolas, monospace;
  font-size: 0.86rem;
  line-height: 1.5;
  resize: vertical;
}
.hint { color: var(--muted); font-size: 0.82rem; margin-top: 8px; }
.warn-text { color: var(--warn-color); font-size: 0.82rem; margin-top: 6px; }
footer {
  margin-top: 48px;
  padding-top: 20px;
  border-top: 1px solid var(--line);
  color: var(--muted);
  font-size: 0.85rem;
  text-align: center;
}
footer a { color: var(--primary-color); text-decoration: none; }
.login-wrap {
  display: flex;
  justify-content: center;
  align-items: center;
  min-height: 100vh;
  padding: 20px;
}
.login-box { width: 360px; }
.login-box h1 { color: var(--primary-color); font-size: 1.4rem; }
.login-box p { color: var(--muted); font-size: 0.9rem; }
input[type="password"] {
  width: 100%;
  padding: 11px 14px;
  margin-bottom: 14px;
  border-radius: 8px;
  border: 1px solid var(--line);
  background: var(--bg);
  color: var(--text);
  font-family: inherit;
  font-size: 1rem;
}
.full { width: 100%; }
"""

JS = """
const REFRESH_MS = 5000;

function fmtUptime(seconds) {
  const s = Number(seconds) || 0;
  if (s < 60) return Math.round(s) + ' с';
  const m = Math.floor(s / 60);
  if (m < 60) return m + ' мин ' + Math.round(s % 60) + ' с';
  const h = Math.floor(m / 60);
  return h + ' ч ' + (m % 60) + ' мин';
}

async function refreshModules() {
  try {
    const r = await fetch('/api/modules.json', { cache: 'no-store' });
    if (!r.ok) return;
    const data = await r.json();
    for (const m of data.modules || []) {
      const row = document.querySelector('tr[data-key="' + m.key + '"]');
      if (!row) continue;
      const state = row.querySelector('.state');
      if (state) {
        state.className = 'state state-' + m.state;
        state.textContent = m.state_label || m.state;
      }
      const pid = row.querySelector('.cell-pid');
      if (pid) pid.textContent = m.pid || '—';
      const up = row.querySelector('.cell-uptime');
      if (up) up.textContent = m.uptime ? fmtUptime(m.uptime) : '—';
      const restarts = row.querySelector('.cell-restarts');
      if (restarts) restarts.textContent = m.restarts || 0;
    }
  } catch (e) { /* сеть упала — просто ждём следующий цикл */ }
}

function setBusy(text) {
  document.body.innerHTML =
    '<div style="padding:80px 20px;text-align:center;font-family:sans-serif;' +
    'color:var(--text);font-size:1.1rem">' + text + '</div>';
}

async function post(url, opts) {
  const r = await fetch(url, opts || { method: 'POST' });
  const j = await r.json().catch(() => ({}));
  if (r.status === 409) { alert('Операция уже идёт'); return null; }
  if (!r.ok) { alert(JSON.stringify(j)); return null; }
  return j;
}

async function moduleToggle(key, action) {
  if (await post('/module/' + encodeURIComponent(key) + '/' + action)) location.reload();
}

async function moduleRestart(key) {
  if (await post('/module/' + encodeURIComponent(key) + '/restart')) location.reload();
}

async function moduleUpdate(key) {
  if (await post('/module/' + encodeURIComponent(key) + '/update')) {
    setBusy('⏳ Обновляю ' + key + '…');
    location.reload();
  }
}

async function checkUpdates() {
  const r = await post('/modules/check-updates');
  if (!r) return;
  const available = r.available || [];
  if (available.length) {
    alert('Доступны обновления: ' + available.join(', '));
  } else {
    alert('Обновлений нет');
  }
  location.reload();
}

async function applyUpdates() {
  if (!confirm('Подтянуть все обновления и перезапустить изменённые модули?')) return;
  if (await post('/modules/apply-updates')) {
    setBusy('⏳ Подтягиваю обновления…');
    location.reload();
  }
}

async function moduleAll() {
  if (await post('/modules/enable-all')) {
    setBusy('⏳ Включаю все модули…');
    location.reload();
  }
}

async function syncModules() {
  if (await post('/sync-modules')) {
    setBusy('⏳ Синхронизация модулей…');
    const wait = setInterval(async () => {
      const s = await fetch('/sync-status', { cache: 'no-store' })
        .then(x => x.json()).catch(() => null);
      if (s && !s.running) {
        clearInterval(wait);
        const errs = (s.results || []).filter(m => m.error);
        if (errs.length) alert('Ошибки:\\n' + errs.map(e => e.key + ': ' + e.error).join('\\n'));
        location.reload();
      }
    }, 1500);
  }
}

async function restartAll() {
  if (await post('/restart-bot')) {
    setBusy('⏳ Перезапускаю все модули…');
    location.reload();
  }
}

async function hardRestart() {
  if (!confirm('Жёсткий рестарт панели? Хостинг поднимет процесс заново.')) return;
  if (await post('/restart-all')) setBusy('⏳ Панель перезапускается…');
}

document.addEventListener('DOMContentLoaded', () => {
  const hasRows = document.querySelector('tr[data-key]');
  if (hasRows) setInterval(refreshModules, REFRESH_MS);
});
"""

STATE_LABELS = {
    "running": "работает",
    "starting": "запускается",
    "restarting": "перезапускается",
    "waiting": "ждёт соседей",
    "failed": "ошибка",
    "stopped": "остановлен",
}


def esc(value) -> str:
    return html_escape.escape("" if value is None else str(value))


def state_label(state: str) -> str:
    return STATE_LABELS.get(state, state)


# ============================================================
# ФРАГМЕНТЫ
# ============================================================
def _update_html(row: dict) -> str:
    """Пометка о доступном обновлении и текущей ревизии."""
    if not row.get("local_revision"):
        return ""

    short = str(row["local_revision"])[:7]
    parts = [f'<span class="rev" title="текущая ревизия">{esc(short)}</span>']

    if row.get("update_available"):
        remote = str(row.get("remote_revision") or "")[:7]
        parts.append(
            f'<span class="rev-new" title="в репозитории новый коммит '
            f'{esc(remote)}">есть обновление</span>'
        )

    return '<div class="rev-row">' + " ".join(parts) + "</div>"


def _web_html(row: dict) -> str:
    """Ссылка на веб-интерфейс модуля, если он его объявил."""
    if not row.get("web"):
        return ""

    port = row.get("web_port")
    if not port:
        return '<div class="rev-row"><span class="rev">веб: порт не выделен</span></div>'

    key_q = esc(row["key"])
    base = f"/m/{key_q}/"
    route = (row.get("web_path") or "").strip("/")

    return (
        '<div class="rev-row">'
        f'<a class="web-link" href="{base}" target="_blank" rel="noopener">'
        f"🌐 открыть интерфейс</a>"
        f'<span class="rev" title="локальный порт модуля">{esc(port)}</span>'
        + (
            f'<span class="rev" title="префикс путей">{esc("/" + route)}</span>'
            if route else ""
        )
        + "</div>"
    )


def _deps_html(row: dict) -> str:
    """Зависимости модуля от соседей: обязательные и рекомендуемые."""
    requires = row.get("requires") or []
    recommends = row.get("recommends") or []
    if not requires and not recommends:
        return ""

    missing_req = set(row.get("missing_requires") or [])
    missing_rec = set(row.get("missing_recommends") or [])

    items = []
    for name in requires:
        css = "env-missing" if name in missing_req else "env-ok"
        state = "не работает" if name in missing_req else "работает"
        items.append(
            f'<span class="{css}" title="обязательный сосед: {state}">'
            f'{esc(name)}</span>'
        )
    for name in recommends:
        css = "env-missing" if name in missing_rec else "env-ok"
        state = "не работает" if name in missing_rec else "работает"
        items.append(
            f'<span class="{css}" title="рекомендуемый сосед: {state}">'
            f'{esc(name)}?</span>'
        )

    return '<div class="env-list">' + " ".join(items) + "</div>"


def _env_list_html(row: dict) -> str:
    """Список переменных, которые модуль объявил в module.yaml."""
    declared = row.get("env_declared") or []
    if not declared:
        return ""

    missing = set(row.get("missing_env") or [])
    items = []
    for item in declared:
        name = item.get("name", "")
        mark = "✗" if name in missing else "✓"
        css = "env-missing" if name in missing else "env-ok"
        bits = ["обязательная" if item.get("required") else "необязательная"]
        if item.get("default") is not None:
            bits.append(f"по умолчанию {item['default']}")
        if item.get("description"):
            bits.append(item["description"])
        title = "; ".join(bits)
        items.append(
            f'<span class="{css}" title="{esc(title)}">{mark} {esc(name)}</span>'
        )

    return '<div class="env-list">' + " ".join(items) + "</div>"


def module_row(row: dict) -> str:
    """Одна строка таблицы модулей."""
    state = row.get("state", "stopped")
    details = []
    if not row.get("enabled"):
        details.append("выключен")
    if not row.get("present"):
        details.append("не синхронизирован")
    if row.get("deps"):
        details.append("зависимости: " + str(row["deps"]))
    if row.get("entry"):
        details.append("вход: " + str(row["entry"]))

    error = ""
    if row.get("error"):
        error = f'<div class="err">{esc(row["error"])}</div>'

    if row.get("missing_env"):
        error += (
            '<div class="err">не заданы переменные: '
            + esc(", ".join(row["missing_env"])) + "</div>"
        )

    env_html = _env_list_html(row)
    update_html = _update_html(row)
    web_html = _web_html(row)
    deps_html = _deps_html(row)

    return f"""
      <tr data-key="{esc(row['key'])}">
        <td>
          <div><b>{esc(row.get('name') or row['key'])}</b></div>
          <div><code>{esc(row['key'])}</code></div>
          <div class="src">{esc(row.get('source') or '—')}</div>
        </td>
        <td>
          <div class="state state-{esc(state)}">{esc(state_label(state))}</div>
          {error}
          {update_html}
          {web_html}
          {deps_html}
          {env_html}
        </td>
        <td class="details">
          <div>PID: <span class="cell-pid">{esc(row.get('pid') or '—')}</span></div>
          <div>Аптайм: <span class="cell-uptime">{esc(row.get('uptime_text') or '—')}</span></div>
          <div>Рестартов: <span class="cell-restarts">{esc(row.get('restarts') or 0)}</span></div>
          <div>{esc(' · '.join(details))}</div>
        </td>
        <td>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            {module_buttons(row)}
          </div>
        </td>
      </tr>
    """


def module_buttons(row: dict) -> str:
    key_q = esc(row["key"])
    enabled = row.get("enabled")
    present = row.get("present")

    restart_btn = (
        f'<button type="button" class="icon-btn" title="Перезапустить модуль" '
        f'onclick="moduleRestart(\'{key_q}\')">↻</button>'
    )

    if not present and enabled:
        return (
            '<button type="button" disabled title="Ещё не синхронизирован">'
            'нет файлов</button>' + restart_btn + update_button(row)
        )

    if enabled:
        toggle = (
            f'<button type="button" onclick="moduleToggle(\'{key_q}\',\'disable\')">'
            f'⏻ Выключить</button>'
        )
    else:
        toggle = (
            f'<button type="button" class="btn-primary" '
            f'onclick="moduleToggle(\'{key_q}\',\'enable\')">▶ Включить</button>'
        )

    return toggle + restart_btn + update_button(row)


def update_button(row: dict) -> str:
    """Кнопка подтягивания обновления: подсвечена, если оно есть."""
    if not row.get("local_revision"):
        return ""

    key_q = esc(row["key"])
    css = "btn-warn" if row.get("update_available") else ""
    return (
        f'<button type="button" class="{css}" title="Подтянуть обновление из git '
        f'и перезапустить модуль" '
        f'onclick="moduleUpdate(\'{key_q}\')">↓</button>'
    )


def modules_table(rows: list[dict]) -> str:
    if not rows:
        return '<p class="empty">В conf.yaml нет секции modules.</p>'
    if len(rows) == 1 and "key" not in rows[0] and rows[0].get("error"):
        return f'<p class="err">{esc(rows[0]["error"])}</p>'

    body = "".join(module_row(row) for row in rows if "key" in row)
    return f"""
    <div class="card" style="padding:0;overflow:hidden">
      <table>
        <thead>
          <tr>
            <th>Модуль</th>
            <th>Состояние</th>
            <th>Детали</th>
            <th>Действия</th>
          </tr>
        </thead>
        <tbody>{body}</tbody>
      </table>
    </div>
    """


def page(
    *,
    title: str,
    subtitle: str,
    body: str,
    theme: str = "dark",
    footer_html: str = "",
    extra_js: str = "",
) -> str:
    theme_attr = "" if theme == "auto" else f' data-theme="{theme}"'
    color_scheme = "light dark" if theme == "auto" else theme
    footer = f"<footer>{footer_html}</footer>" if footer_html else ""
    return f"""<!DOCTYPE html>
<html lang="ru"{theme_attr}>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="{color_scheme}">
  <title>{esc(title)}</title>
  <link rel="icon" href="data:,">
  <style>{CSS}</style>
</head>
<body>
  <div class="container">
    <header>
      <h1>{esc(title)}</h1>
      <p class="subtitle">{esc(subtitle)}</p>
    </header>
    {body}
    {footer}
  </div>
  <script>{JS}</script>
  {f"<script>{extra_js}</script>" if extra_js else ""}
</body>
</html>"""


def login_page(title: str, heading: str, hint: str, button: str, error: str = "") -> str:
    err_html = f'<p style="color:#f87171;margin:0 0 1rem">{esc(error)}</p>' if error else ""
    body = f"""
    <div class="login-wrap">
      <div class="login-box card">
        <h1>{esc(heading)}</h1>
        <p>{esc(hint)}</p>
        {err_html}
        <form method="POST" action="/login">
          <input type="password" name="token" placeholder="ADMIN_TOKEN" autocomplete="off">
          <button type="submit" class="btn-primary full">{esc(button)}</button>
        </form>
      </div>
    </div>
    """
    return f"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title>
<link rel="icon" href="data:,">
<style>{CSS}</style></head>
<body>{body}</body></html>"""
