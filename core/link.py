"""
Шина взаимодействия модулей.

Модули не общаются напрямую и не знают портов друг друга. Всё идёт через
панель — она единая точка: брокер вызовов, реестр обнаружения, очередь
событий и общее хранилище.

Зачем через панель, а не напрямую:

  * модуль не обязан знать, где живёт сосед: он спрашивает панель по ключу;
  * панель видит все вызовы и может их логировать и ограничивать;
  * переезд модуля на другой порт ничего не ломает у соседей;
  * модули остаются изолированными: падение одного не рвёт связи других.

Три сценария, которые поддерживаются:

  1. вызовы  — модуль A вызывает HTTP-путь модуля B;
  2. события — A публикует событие, подписчики забирают новые;
  3. состояние — общее key-value хранилище для координации.

Доступ только по внутреннему токену: модуль получает его в окружении
(PANEL_INTERNAL_TOKEN), админские токены ему не передаются.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

# Сколько событий помнить на модуль-подписчик по умолчанию.
DEFAULT_EVENT_BUFFER = 1000

# Предел размера значения в общем хранилище: защита от случайной простыни.
MAX_STATE_BYTES = 256 * 1024

# Предел размера события.
MAX_EVENT_BYTES = 64 * 1024


class LinkError(RuntimeError):
    """Операция шины невозможна: нет модуля, превышен лимит, неверные данные."""


# ============================================================
# ВНУТРЕННИЙ ТОКЕН
# ============================================================
_token: str | None = None
_token_lock = threading.Lock()


def internal_token() -> str:
    """Токен для обращения модулей к шине.

    Генерируется при старте панели и живёт в памяти процесса: модули
    получают его в окружении, снаружи он неизвестен. Отдельный от
    ADMIN_TOKEN_*: модуль не должен уметь управлять панелью.
    """
    global _token
    with _token_lock:
        if _token is None:
            env_value = (os.getenv("PANEL_INTERNAL_TOKEN") or "").strip()
            _token = env_value or secrets.token_urlsafe(32)
        return _token


def check_token(presented: str | None) -> bool:
    """Сверяет токен из заголовка с внутренним. Сравнение постоянного времени."""
    if not presented:
        return False
    return secrets.compare_digest(presented, internal_token())


# ============================================================
# СОБЫТИЯ
# ============================================================
class EventBus:
    """Очередь событий с курсором на каждого подписчика.

    Событие получает монотонный номер. Подписчик приходит со своим
    курсором и забирает всё новее него. Так не нужны ни сокеты, ни
    постоянные соединения: модуль опрашивает шину, когда ему удобно.
    """

    def __init__(self, buffer_size: int = DEFAULT_EVENT_BUFFER) -> None:
        self._lock = threading.Lock()
        self._events: deque[dict] = deque(maxlen=buffer_size)
        self._next_id = 1

    def publish(
        self,
        topic: str,
        payload: Any,
        source: str | None = None,
    ) -> dict:
        """Добавляет событие в очередь."""
        topic = (topic or "").strip()
        if not topic:
            raise LinkError("нужен topic события")

        encoded = json.dumps(payload, ensure_ascii=False)
        if len(encoded.encode("utf-8")) > MAX_EVENT_BYTES:
            raise LinkError(
                f"событие больше {MAX_EVENT_BYTES} байт — сократи payload"
            )

        with self._lock:
            event = {
                "id": self._next_id,
                "topic": topic,
                "source": source,
                "payload": payload,
                "ts": time.time(),
            }
            self._next_id += 1
            self._events.append(event)
            return dict(event)

    def since(self, cursor: int, topics: list[str] | None = None,
              limit: int = 100) -> dict:
        """События новее курсора, необязательно отфильтрованные по темам."""
        with self._lock:
            newest = self._next_id - 1
            # Если курсор отстал больше, чем длина буфера, часть событий
            # потеряна — честно сообщаем об этом.
            oldest_kept = self._events[0]["id"] if self._events else self._next_id
            dropped = cursor + 1 < oldest_kept and cursor < newest

            selected = [
                dict(e) for e in self._events
                if e["id"] > cursor
                and (topics is None or e["topic"] in topics)
            ]

            result = selected[:limit]
            # Курсор двигаем по всем просмотренным, а не только отданным:
            # иначе при limit выборка зациклится на первых событиях.
            next_cursor = result[-1]["id"] if result else newest

            return {
                "events": result,
                "cursor": next_cursor,
                "newest": newest,
                "dropped": dropped,
            }

    def snapshot(self) -> dict:
        """Сводка для панели: сколько событий и последние темы."""
        with self._lock:
            events = list(self._events)
        topics: dict[str, int] = {}
        for event in events:
            topics[event["topic"]] = topics.get(event["topic"], 0) + 1
        return {
            "buffered": len(events),
            "newest": self._next_id - 1,
            "topics": topics,
        }


# ============================================================
# ОБЩЕЕ СОСТОЯНИЕ
# ============================================================
class SharedState:
    """Key-value хранилище, общее для модулей.

    Живёт в памяти и сохраняется в файл: на бесплатном хостинге диск
    эфемерный, но в пределах жизни процесса состояние общее, а при
    перезапуске подтягивается с диска, если он сохранился.
    """

    def __init__(self, path: Path | None = None) -> None:
        self._lock = threading.Lock()
        self._path = path
        self._data: dict[str, dict[str, Any]] = {}
        self._load()

    # ---------- файл ----------

    def _load(self) -> None:
        if self._path is None or not self._path.is_file():
            return
        try:
            raw = self._path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError):
            return
        if isinstance(data, dict):
            self._data = {
                str(ns): dict(values)
                for ns, values in data.items()
                if isinstance(values, dict)
            }

    def _save(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(self._data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(self._path)
        except OSError:
            pass

    # ---------- операции ----------

    def get(self, namespace: str, key: str | None = None) -> Any:
        """Значение по ключу или весь неймспейс."""
        with self._lock:
            values = self._data.get(namespace, {})
            if key is None:
                return dict(values)
            if key not in values:
                raise LinkError(f"нет значения {namespace}/{key}")
            return values[key]

    def put(self, namespace: str, key: str, value: Any) -> dict:
        """Записывает значение. Возвращает записанное."""
        encoded = json.dumps(value, ensure_ascii=False)
        if len(encoded.encode("utf-8")) > MAX_STATE_BYTES:
            raise LinkError(
                f"значение больше {MAX_STATE_BYTES} байт — храни файл, а не состояние"
            )

        with self._lock:
            self._data.setdefault(namespace, {})[key] = value
            self._save()
        return {"namespace": namespace, "key": key, "value": value}

    def delete(self, namespace: str, key: str | None = None) -> bool:
        """Удаляет ключ или весь неймспейс."""
        with self._lock:
            if key is None:
                removed = self._data.pop(namespace, None) is not None
            else:
                values = self._data.get(namespace, {})
                removed = values.pop(key, None) is not None
                if not values:
                    self._data.pop(namespace, None)
            if removed:
                self._save()
            return removed

    def namespaces(self) -> dict[str, int]:
        """Сводка: неймспейс → число ключей."""
        with self._lock:
            return {ns: len(values) for ns, values in self._data.items()}


# ============================================================
# ШИНА ЦЕЛИКОМ
# ============================================================
class LinkBus:
    """Всё вместе: события, состояние и реестр модулей."""

    def __init__(self, state_path: Path | None = None) -> None:
        self.events = EventBus()
        self.state = SharedState(state_path)

    def summary(self) -> dict:
        """Сводка для панели и диагностики."""
        return {
            "events": self.events.snapshot(),
            "state": self.state.namespaces(),
        }
