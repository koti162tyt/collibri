# Гайд по созданию модуля для Collibri

Практическое руководство: как написать модуль с нуля, положить его в
репозиторий и подключить к ядру. Всё описанное проверено на живом ядре.

---

## 1. Что такое модуль

Модуль — это **отдельный git-репозиторий**. Ядро Collibri:

1. клонирует репозиторий в свою папку `modules/<ключ>`;
2. ставит его зависимости в изолированный каталог;
3. запускает точку входа **отдельным процессом**;
4. читает его stdout в лог панели и перезапускает при падении.

Модули работают параллельно и изолированно: падение одного не задевает
ядро и соседей, обновление одного не перезапускает остальные.

Минимальный модуль — **два файла**: `module.yaml` и файл-точка входа.

```
my-module/
├── module.yaml        обязателен: манифест
├── bot.py             точка входа (любое имя, задаётся в манифесте)
└── requirements.txt   необязателен: зависимости
```

---

## 2. Быстрый старт

### Шаг 1. Манифест

Создай `module.yaml` в корне репозитория:

```yaml
name: "My module"
description: "Что делает модуль, одной строкой"
entry: bot.py
```

Поля `name` и `description` необязательны: если их нет, ядро возьмёт имя
из названия репозитория (`my-bot` → `My Bot`), а описание — первый абзац
`README.md` без разметки.

`entry` обязателен (или `main`, или `script`). Это файл, который ядро
запустит.

### Шаг 2. Точка входа

Создай `bot.py`:

```python
import sys
import time

def log(message: str) -> None:
    # flush=True обязателен: без него ядро не увидит лог вовремя.
    print(f"[my-module] {message}", flush=True)

def main() -> int:
    log("старт")

    while True:
        log("работаю")
        time.sleep(5)

if __name__ == "__main__":
    sys.exit(main())
```

Всё. Модуль уже пригоден для запуска.

### Шаг 3. Репозиторий и подключение

```bash
git init -b main
git add .
git commit -m "Первый модуль"
git remote add origin https://github.com/ПОЛЬЗОВАТЕЛЬ/my-module.git
git push -u origin main
```

В `conf.yaml` ядра:

```yaml
modules:
  - repo: https://github.com/ПОЛЬЗОВАТЕЛЬ/my-module
```

Ядро склонирует модуль и запустит его само. Включать вручную не нужно:
объявление в конфиге — и есть включение.

---

## 3. Правила, которые ядро предъявляет к модулю

### 3.1. Работай при cwd = корень репозитория

Ядро запускает процесс с рабочим каталогом = папка модуля. Но полагаться
на это не стоит: считай пути от файла.

```python
import os
from pathlib import Path

# Плохо: сломается, если запустят из другого каталога.
data = open("state.json")

# Хорошо:
MODULE_ROOT = Path(__file__).resolve().parent
data = open(MODULE_ROOT / "state.json")
```

### 3.2. Не открывай порт наружу

Внешний порт у ядра **один**. Если модуль попытается занять свой, на
хостинге с одним портом он просто не поднимется.

Нужен HTTP — слушай **локальный** порт, который выдаст ядро (см. § 6).

### 3.3. Писать логи в stdout с flush

Ядро читает stdout процесса построчно и показывает в панели. Поэтому:

```python
print("сообщение", flush=True)   # хорошо
print("сообщение")               # может не дойти вовремя — буфер
logging.basicConfig(stream=sys.stdout)  # тоже годится
```

В stderr — только настоящие ошибки. Ядро сливает оба потока в один лог.

### 3.4. Коды выхода

| Код | Значение | Что делает ядро |
|---|---|---|
| `0` | штатное завершение или остановка сигналом | не перезапускает |
| не `0` | падение | перезапустит (до `max_restarts`, по умолчанию 5) |

Если модуль исчерпал лимит рестартов, ядро оставит его в состоянии
**ошибка** и не будет воскрешать само — чтобы падение в цикле не крутилось
бесконечно. Поднять можно кнопкой в панели.

### 3.5. Обработка остановки

Ядро гасит модуль сигналом. Оформи аккуратно:

```python
import signal
import sys

class Shutdown:
    def __init__(self):
        self.requested = False

    def install(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, self._handle)
            except (ValueError, OSError):
                pass          # сигнал недоступен на этой платформе

    def _handle(self, signum, frame):
        self.requested = True

shutdown = Shutdown()
shutdown.install()

while not shutdown.requested:
    ...  # работа
```

**Важно про Windows:** `terminate()` убивает процесс сразу, не доставляя
SIGTERM. Поэтому остановку по сигналу там проверить нельзя — используй
флаг `--once` для тестов (см. § 8).

---

## 4. Манифест полностью

```yaml
# Имя и описание. Необязательны: без них ядро возьмёт имя репозитория
# и первый абзац README.
name: "My module"
description: "Короткое описание для панели"

# Точка входа. Одно из: entry | main | script. Обязательно.
entry: bot.py

# Рабочий каталог внутри модуля. Необязательно, по умолчанию корень.
working_dir: "."

# Веб-интерфейс. См. § 6.
web: true
web_path: stats

# Требования к окружению. См. § 5.
env:
  API_TOKEN:
    required: true
    description: "токен доступа к API"
  LOG_LEVEL:
    default: "info"
  WEBHOOK:
    description: "URL для уведомлений"
  SHARED_SECRET:
    value: "${SHARED_SECRET}"
    secret: true
```

Все поля, кроме точки входа, необязательны.

---

## 5. Переменные окружения

Модуль **сам объявляет**, что ему нужно. Три формы записи:

```yaml
env:
  # 1. Просто значение — как есть.
  HEALTH_PORT: "off"

  # 2. Объявление с параметрами.
  API_TOKEN:
    required: true              # без неё модуль не запустится
    description: "токен API"    # видно в панели

  LOG_LEVEL:
    default: "info"             # подставится, если переменной нет

  # 3. Подстановка из окружения ядра: секрет живёт в настройках панели,
  #    а не в репозитории.
  SHARED_SECRET:
    value: "${SHARED_SECRET}"
    secret: true
```

### Приоритет источников

```
значение в conf.yaml ядра  →  объявление в module.yaml  →  окружение  →  default
```

### Поведение

| Ситуация | Что делает ядро |
|---|---|
| обязательная не задана | **не запускает модуль**, пишет в лог и панель, какой переменной нет |
| необязательной нет | запускает, в панели помечает её ✗ |
| `${VAR}`, а VAR не задана | подставляет пустую строку |
| default задан | подставляет его |

### Почему `${...}`, а не сами токены

Держать токены в репозитории нельзя, а в манифесте нужны имена. Поэтому:

```yaml
env:
  DISCORD_TOKEN: "${DISCORD_TOKEN}"
```

Ядро подставит значение из своего окружения. На Render — переменная в
настройках сервиса, локально — в переменных среды.

> **Не оставляй литерал `${VAR}` без подстановки.** До исправления ядро
> передавало модулю строку `${DISCORD_TOKEN}` как значение, и модуль
> принимал её за настоящий токен, падая позже с невнятной ошибкой.

---

## 6. Веб-интерфейс модуля

Модуль **не занимает внешний порт**. Если нужны свои HTTP-пути:

```yaml
web: true
web_path: stats        # необязательный префикс
```

Ядро:

1. выдаёт модулю **локальный** порт на `127.0.0.1`;
2. проксирует к нему запросы по `/m/<ключ>/...`;
3. показывает в панели ссылку «🌐 открыть интерфейс».

```
браузер → ядро:8080/m/my-module/stats
ядро    → 127.0.0.1:<порт>/stats
```

### Что получает модуль

| Переменная | Значение |
|---|---|
| `PANEL_MODULE_PORT` | порт для прослушивания |
| `PANEL_MODULE_HOST` | всегда `127.0.0.1` |
| `PANEL_MODULE_KEY` | ключ модуля в панели |
| `PANEL_PUBLIC_PATH` | публичный префикс, например `/stats` |

Порт закрепляется за модулем и переживает перезапуски.

### Минимальный сервер на стандартной библиотеке

```python
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ["PANEL_MODULE_PORT"])

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"status": "ok"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass          # логи запросов пишет ядро

ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
```

Сервер поднимай в отдельном потоке, чтобы не блокировать работу модуля.

### Flask в модуле

Можно, но с оговорками:

```python
import os
from flask import Flask

app = Flask("my-module")

@app.route("/stats")
def stats():
    return {"ok": True}

if __name__ == "__main__":
    app.run(
        host="127.0.0.1",
        port=int(os.environ["PANEL_MODULE_PORT"]),
        use_reloader=False,   # обязательно!
    )
```

`use_reloader=False` критичен: перезагрузчик Flask запускает **второй
процесс**, ядро следит за одним и сбивается с PID.

Flask кладётся в `requirements.txt` **модуля** — ядро поставит его
изолированно, версия панели не пострадает.

### Публичный доступ: клиенты без токена панели

По умолчанию `/m/<ключ>/...` закрыт токеном панели. Это мешает, когда к
модулю ходят **внешние клиенты со своей авторизацией**: OpenAI-совместимые
SDK, harness, вебхуки. Они присылают свой ключ в `Authorization` и не
знают токена панели.

Для такого модуля добавь в манифест:

```yaml
web: true
public: true
```

Тогда:

- панель пропускает запросы **без** своего токена;
- заголовок `Authorization` клиента передаётся модулю как есть;
- остальные модули остаются закрытыми.

Проверка в панели: `/api/modules.json` показывает `"public": true`.

Пример — ретранслятор, через который клиент ходит как в обычный API:

```
клиент → панель:8080/m/retro-slave-module/v1/chat/completions
          Authorization: Bearer <ключ клиента>
панель → 127.0.0.1:<порт>/v1/chat/completions
          Authorization: Bearer <ключ клиента>
модуль → https://tokenharbor.ai/v1/chat/completions
```

Ключ клиента доходит до upstream, токен панели не участвует.

> **Осторожно.** `public: true` означает, что модуль доступен всем, кто
> знает его адрес. Ставь только там, где модуль сам проверяет
> авторизацию — например, требует ключ от upstream.

### Потоковая передача (SSE, стриминг LLM)

Панель проксирует ответ **потоком**: читает тело модуля по мере
поступления и сразу отдаёт клиенту. Тебе для этого ничего делать не нужно —
но важно, **как модуль пишет ответ**.

```python
def do_GET(self):
    self.send_response(200)
    self.send_header("Content-Type", "text/event-stream")
    self.send_header("Cache-Control", "no-cache")
    self.end_headers()
    self.wfile.flush()          # ← заголовки уходят сразу

    for token in model_stream():
        self.wfile.write(f"data: {token}\n\n".encode())
        self.wfile.flush()      # ← каждый кусок сразу клиенту
```

| Обязательно | Почему |
|---|---|
| `self.wfile.flush()` после заголовков | иначе клиент ждёт первого куска |
| `flush()` после каждого куска | без него данные копятся в буфере модуля |
| `Transfer-Encoding: chunked` или `Content-Length` | иначе клиент не знает, где конец |

Без `flush()` получится так: модуль отдаёт «по кускам», а клиент видит всё
одним блоком в конце. Это самая частая причина «стриминг не работает».

Проверка, что поток идёт:

```bash
curl -N http://панель:8080/m/твой-модуль/stream
```

`-N` отключает буферизацию curl. Если токены появляются постепенно —
всё правильно.

---

## 7. Зависимости

Свои пакеты перечисли в `requirements.txt` в корне модуля:

```txt
flask>=3.0,<4
httpx>=0.27,<1
```

Ядро ставит их в отдельный каталог `module-deps/<ключ>` через
`pip --target` и запускает модуль через изолятор, который ставит этот
каталог первым в `sys.path`.

### Почему изоляция обязательна

Без неё вышла бы такая ошибка:

```
ImportError: cannot import name 'iter_multi_items'
  flask    ← из системного site-packages
  werkzeug ← из каталога модуля
```

`PYTHONPATH` идёт **после** `site-packages`, поэтому при совпадении имён
побеждает системный пакет: модуль получал `flask` из системы и `werkzeug`
из своего каталога, и версии не сходились. Ядро решает это загрузчиком
`core/isolate.py`, который чистит путь и оставляет только пакеты модуля.

### Что это значит для тебя

- Пиши `requirements.txt` как для обычного проекта — ядро всё изолирует.
- Не полагайся на пакеты, установленные в системе: их может не быть.
- Версия Flask у твоего модуля может отличаться от версии ядра — это
  нормально.

### Указать свой путь к файлу зависимостей

```yaml
modules:
  - repo: https://github.com/user/my-module
    requirements: "backend/requirements.txt"
```

---

## 8. Взаимодействие модулей

Модули не знают друг о друге и не знают портов соседей. Всё общение идёт
через панель: она брокер, реестр и хранилище одновременно.

```
модуль A ──► панель ──► модуль B
             │
             ├─ реестр: кто вообще есть
             ├─ очередь событий
             └─ общее состояние
```

### Зачем через панель, а не напрямую

| Напрямую | Через панель |
|---|---|
| A должен знать порт B | A знает только ключ |
| переезд B ломает A | порты переназначаются незаметно |
| вызовы не видно | в логе панели виден каждый вызов |
| A может звать кого угодно | доступ по внутреннему токену |

### Что модуль получает в окружении

| Переменная | Назначение |
|---|---|
| `PANEL_URL` | адрес панели, куда обращаться |
| `PANEL_INTERNAL_TOKEN` | токен шины; админских токенов модуль не видит |

### Клиент

Скопируй `core/link_client.py` из репозитория ядра в свой модуль как
`link.py`. Зависимостей нет, только стандартная библиотека.

```python
from link import Link

link = Link()
```

### 1. Кто есть рядом

```python
for peer in link.peers():
    print(peer["key"], peer["state"], peer["web"])
```

Пример ответа:

```json
{"peers": [
  {"key": "relay-module", "name": "Relay", "state": "running",
   "web": true, "web_path": "/stats", "call_path": "/link/call/relay-module"}
], "count": 1}
```

### 2. Вызов соседа

```python
answer = link.call("other-module", "/stats", method="GET")
if answer.ok():
    print(answer.json())
else:
    print("код", answer.status, answer.text())
```

`call` возвращает `Response` с полями `status`, `body`, `headers` и
методами `ok()`, `json()`, `text()`. Панель переправляет запрос на
локальный порт соседа, поэтому у соседа должен быть `web: true`.

Можно передать тело:

```python
link.call("worker", "/task", method="POST", body={"task": "cleanup"})
```

### 3. События

Публикация — модуль не знает, кто слушает:

```python
link.publish("order.created", {"id": 42, "sum": 900})
```

Приём — со своим курсором:

```python
cursor = 0                       # храни между вызовами

while running:
    result = link.events(since=cursor, topics=["order.created"])
    for event in result["events"]:
        handle(event["payload"])

    cursor = result["cursor"]    # в следующий раз берём новее
    time.sleep(2)
```

Поля ответа:

| Поле | Значение |
|---|---|
| `events` | список событий новее курсора |
| `cursor` | курсор для следующего вызова |
| `newest` | номер последнего события в шине |
| `dropped` | `true`, если часть событий уже вытеснена из буфера |

Курсор двигается по отданным событиям, поэтому повторный вызов не
вернёт их снова. Если `dropped: true` — модуль опрашивал реже, чем
буфер успевал переполняться: либо опрашивай чаще, либо увеличь буфер.

События живут в памяти панели и **не переживают перезапуск**. Для
долгого состояния используй общее хранилище.

### 4. Общее состояние

```python
link.state_put("shared", "schema_version", 3)
version = link.state_get("shared", "schema_version")

# весь неймспейс целиком
all_values = link.state_get("shared")

link.state_delete("shared", "old_key")
```

Ограничения: ключ — до 256 КБ, значение — до 256 КБ. Для файлов это
хранилище не годится, для флагов и координат — в самый раз.

Состояние сохраняется в `link-state.json` рядом с каталогом модулей и
переживает перезапуск панели, если диск не сброшен хостингом.

### Автономный запуск

Если модуль запущен без панели, клиент бросит понятную ошибку:

```python
from link import Link, LinkUnavailable

link = Link()
try:
    link.publish("test", {})
except LinkUnavailable:
    print("шина недоступна — работаю автономно")
```

Всегда оборачивай обращения к шине: модуль должен работать и без панели.

### Прямой доступ для отладки

Админ панели может проверить шину через HTTP:

| Маршрут | Назначение |
|---|---|
| `GET /link/peers` | кто есть |
| `ANY /link/call/<key>/<path>` | вызвать соседа |
| `POST /link/events` | опубликовать |
| `GET /link/events?since=N` | забрать новые |
| `GET /link/state/<ns>/<key>` | прочитать |
| `PUT /link/state/<ns>/<key>` | записать |
| `GET /link/summary` | сводка шины |

### Зависимости от соседних модулей

Модуль может объявить, что ему нужны другие модули. Тогда ядро само
проследит порядок запуска и не поднимет модуль, если сосед недоступен.

В `module.yaml`:

```yaml
requires: [base-module]        # без них модуль НЕ запускается
recommends: [log-module]       # без них работает, но в панели видно
```

Как это работает:

| Ситуация | Что делает ядро |
|---|---|
| сосед из `requires` не объявлен или выключен | модуль в состоянии **ждёт соседей**, процесс не запускается |
| сосед из `requires` появился и работает | модуль запускается сам, без кнопок |
| сосед из `requires` упал или его выключили | модуль останавливается и снова ждёт |
| сосед из `requires` вернулся | модуль поднимается автоматически |
| сосед из `recommends` недоступен | модуль работает, в панели предупреждение |

В панели модуль в ожидании показывает состояние «ждёт соседей» и список
недоступных ключей. В API — поле `missing_requires`.

Связи не «выполняются» автоматически: это только порядок запуска и
предохранитель. Сам вызов соседа делается через шину (§ 8).

> Зависимость не может быть циклической на практике: если A ждёт B, а B
> ждёт A, оба останутся в ожидании навсегда. Ядро это не запрещает —
> следи за графом сам.

---

## 9. Проверка модуля

### Локально, без ядра

```bash
export API_TOKEN=test-token
python bot.py            # работает в цикле
python bot.py --once     # одна итерация и выход с кодом 0
```

Настоятельно рекомендуется поддержать `--once` — это единственный способ
проверить штатный выход на Windows.

### Что проверить

| Проверка | Ожидание |
|---|---|
| без обязательной переменной | код 1 и сообщение, какой не хватает |
| с переменными | код 0 в режиме `--once` |
| токен в логе | замаскирован, не целиком |
| долгий запуск | процесс живёт, пока его не остановят |
| `web: true` | `/m/<ключ>/health` отвечает 200 |

### Под ядром

Подключи модуль в `conf.yaml` и смотри панель: состояние, PID, аптайм,
рестарты, объявленные переменные, ошибки.

Если модуль не поднимается, порядок разбора:

1. **панель → состояние модуля** — покажет последнюю ошибку;
2. **объявленные переменные** — ✗ означает, что ядро её не нашло;
3. **лог модуля** — панель транслирует stdout и stderr построчно;
4. **`/api/logs.json?key=<ключ>`** — то же в JSON, если нужен полный текст.

---

## 10. Разработка и обновления

### Локальная папка вместо git

Пока пишешь модуль, не нужно пушить каждый раз:

```yaml
modules:
  - path: "C:/Users/я/projects/my-module"
    name: "My module (dev)"
```

`path` и `repo` взаимоисключающие. Ядро запустит модуль прямо из папки.

### Обновления из репозитория

Ядро периодически спрашивает git, не появился ли новый коммит, и помечает
в панели «есть обновление».

```yaml
updates:
  check_interval: 300    # как часто проверять, секунды; 0 — выключить
  auto_apply: false      # true — подтягивать сразу без нажатия
```

Обновление перезапускает **только** изменившиеся модули. Если коммит не
сменился, процесс не трогается.

Во время разработки удобнее `path` и ручной рестарт из панели.

---

## 11. Публикация

```bash
git add .
git commit -m "Модуль готов"
git push -u origin main
```

В `conf.yaml` ядра:

```yaml
modules:
  - repo: https://github.com/user/my-module
```

Проверь, что в репозитории **нет**:

- токенов и паролей (только `${VAR}` в манифесте);
- папки `.venv`, `__pycache__`, `*.pyc`;
- файлов состояния вроде `database.db` и `data.json` — добавь их в
  `.gitignore`.

Минимальный `.gitignore`:

```
__pycache__/
*.py[cod]
.venv/
venv/
.env
data/
*.log
*.db
```

---

## 12. Частые ошибки

| Симптом | Причина | Решение |
|---|---|---|
| `капка модуля не найдена` | ссылка не клонируется | проверь `repo`, права доступа |
| `не задана точка входа` | нет `entry` в манифесте | добавь `entry: файл.py` |
| `модуль требует переменные` | обязательная не задана | задай в окружении ядра |
| модуль падает с `ImportError` | пакет не в `requirements.txt` | добавь его |
| модуль работает, но панель показывает `ошибка` | ненулевой код выхода | проверь лог, исправь падение |
| веб не открывается | нет `web: true` | добавь в манифест |
| в панели нет описания | нет README | добавь `README.md` |
| Flask не стартует, два процесса | `use_reloader=True` | поставь `False` |
| лог пустой | нет `flush=True` | добавь во все `print` |

---

## 13. Чек-лист перед публикацией

- [ ] `module.yaml` с полем `entry`
- [ ] точка входа возвращает `0` при штатной остановке
- [ ] все `print` с `flush=True`
- [ ] обязательные переменные объявлены с `required: true`
- [ ] секреты только через `${VAR}`, в репозитории их нет
- [ ] `requirements.txt` со своими зависимостями
- [ ] пути считаются от `__file__`, а не от cwd
- [ ] если есть `web: true` — сервер слушает `PANEL_MODULE_PORT` на `127.0.0.1`
- [ ] `use_reloader=False`, если используется Flask
- [ ] поддержан `--once` для проверки штатного выхода
- [ ] `.gitignore` исключает `.venv`, `__pycache__`, файлы данных
- [ ] `README.md` с описанием — попадёт в панель

---

## Приложение. Готовый скелет

Скопируй и замени содержимое под свою задачу.

**`module.yaml`**

```yaml
name: "My module"
description: "Короткое описание"
entry: bot.py
web: true
env:
  API_TOKEN:
    required: true
    description: "токен доступа к API"
  LOG_LEVEL:
    default: "info"
```

**`bot.py`**

```python
import os
import signal
import sys
import threading
import time

from web import serve

EXIT_OK = 0
EXIT_FAILED = 1


class Shutdown:
    def __init__(self):
        self.requested = False

    def install(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, self._handle)
            except (ValueError, OSError):
                pass

    def _handle(self, signum, frame):
        print(f"[module] сигнал {signum}", flush=True)
        self.requested = True


def main() -> int:
    once = "--once" in sys.argv[1:]
    shutdown = Shutdown()
    shutdown.install()

    token = (os.getenv("API_TOKEN") or "").strip()
    if not token:
        print("[module] не задан API_TOKEN", flush=True)
        return EXIT_FAILED

    level = (os.getenv("LOG_LEVEL") or "info").lower()
    print(f"[module] старт, уровень {level}", flush=True)

    port = (os.getenv("PANEL_MODULE_PORT") or "").strip()
    if port.isdigit():
        threading.Thread(
            target=serve, args=(int(port),), daemon=True
        ).start()

    try:
        n = 0
        while not shutdown.requested:
            n += 1
            print(f"[module] итерация {n}", flush=True)
            if once:
                break
            time.sleep(5)
    except Exception as error:
        import traceback
        print(f"[module] ошибка: {error}", flush=True)
        traceback.print_exc()
        return EXIT_FAILED

    print("[module] остановлен штатно", flush=True)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
```

**`web.py`**

```python
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/health"):
            payload = {"status": "ok"}
        else:
            payload = {"path": self.path}

        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def serve(port: int) -> None:
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
```

**`requirements.txt`** — пусто, если зависимостей нет.

---

## Справочник по окружению

Переменные, которые ядро **само** передаёт модулю:

| Переменная | Назначение |
|---|---|
| `PANEL_MODULE_KEY` | ключ модуля в панели |
| `PANEL_MODULE_HOST` | `127.0.0.1`, если модулю нужен веб |
| `PANEL_MODULE_PORT` | выделенный локальный порт |
| `PANEL_PUBLIC_PATH` | публичный префикс, например `/stats` |
| `PANEL_DEPS_DIR` | каталог зависимостей модуля |
| `PANEL_URL` | адрес панели для обращений к шине |
| `PANEL_INTERNAL_TOKEN` | токен шины взаимодействия |
| `PYTHONPATH` | путь к зависимостям и корню ядра |
| `PYTHONNOUSERSITE` | `1` — чужие пакеты не подмешиваются |

Переменные панели (не модуля):

| Переменная | Назначение |
|---|---|
| `ADMIN_TOKEN_OWNER` | токен владельца: все права |
| `ADMIN_TOKEN_ADMIN` | токен админа: без жёсткого рестарта |
| `ADMIN_TOKEN_JUNIOR` | токен наблюдателя: только просмотр |
| `MODULES_ENABLED` | какие модули запускать: `all`, `all,-gamma`, `alpha,beta` |
| `MODULES_UPDATE_INTERVAL` | как часто проверять обновления, секунды |
| `MODULES_AUTOUPDATE` | `1` — подтягивать обновления автоматически |
