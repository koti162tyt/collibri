"""
Прокси к веб-интерфейсам модулей.

Внешний порт у панели один, модули его не занимают. Модулю, у которого
нужен HTTP-интерфейс, панель выдаёт ЛОКАЛЬНЫЙ порт на 127.0.0.1 и
проксирует к нему запросы по пути /m/<ключ>/...

    браузер  →  панель:8080/m/alpha/stats
    панель   →  127.0.0.1:<порт alpha>/stats
    модуль   →  ответ тем же телом

Так модули могут отдавать любые пути, не открывая ничего наружу: локальный
порт слушает только loopback.

Ответ передаётся ПОТОКОМ: тело upstream читается через read1() и сразу
отдаётся клиенту. Это обязательно для LLM-API (SSE-стриминг токенов),
больших файлов и долгих ответов.

Почему не httpx: он буферизует ответ целиком даже в режиме stream — тело
приходит одним куском только после закрытия соединения. Проверено: httpx
отдаёт первый байт через 2.01 с при общем времени 2.01 с, а http.client с
read1() — через 0.00 с, кусками каждые 0.4 с. Поэтому здесь стандартная
библиотека: read1() отдаёт то, что уже пришло, не дожидаясь заполнения
буфера, а read(n) ждёт ровно n байт и ломает поток.
"""

from __future__ import annotations

import html as html_escape
import http.client
import ssl
from urllib.parse import urlsplit

from flask import Response, request

# Заголовки, которые нельзя передавать дальше как есть.
_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}

# Сколько ждать ответа модуля по умолчанию.
DEFAULT_TIMEOUT = 30.0

# Таймаут для потоковых ответов: между кусками может быть пауза (модель
# думает), поэтому лимит щедрый.
STREAM_TIMEOUT = 600.0

# Размер куска при потоковой отдаче.
CHUNK_SIZE = 8192


def _clean(headers) -> dict:
    """Убирает заголовки, которые ломают проксирование."""
    return {
        name: value
        for name, value in headers.items()
        if name.lower() not in _HOP_BY_HOP
    }


def _wants_stream() -> bool:
    """Просит ли клиент поток."""
    accept = (request.headers.get("Accept") or "").lower()
    if "text/event-stream" in accept:
        return True
    if (request.args.get("stream") or "").strip().lower() in ("1", "true", "yes"):
        return True
    if (request.headers.get("X-Stream") or "").strip().lower() in ("1", "true"):
        return True
    return False


def proxy_request(
    port: int,
    subpath: str,
    timeout: float = DEFAULT_TIMEOUT,
    force_stream: bool = False,
) -> Response:
    """Переправляет текущий запрос модулю на его локальный порт.

    Ответ отдаётся потоком: куски читаются по мере поступления и сразу
    уходят клиенту.
    """
    path = "/" + (subpath or "").lstrip("/")
    if request.query_string:
        path += "?" + request.query_string.decode("latin-1")

    streaming = force_stream or _wants_stream()
    read_timeout = STREAM_TIMEOUT if streaming else timeout

    headers = _clean(request.headers)
    if streaming:
        # Просим без сжатия: иначе тело придётся распаковывать целиком и
        # поток превратится в ожидание конца.
        headers["Accept-Encoding"] = "identity"

    body = request.get_data() or None

    connection = http.client.HTTPConnection(
        "127.0.0.1",
        port,
        timeout=read_timeout,
    )

    try:
        connection.request(
            request.method,
            path,
            body=body,
            headers=headers,
        )
        upstream = connection.getresponse()
    except ConnectionRefusedError:
        connection.close()
        return _error_page(
            502,
            "Модуль не отвечает",
            f"Нет соединения с модулем на локальном порту {port}. "
            "Возможно, он ещё запускается или не поднял HTTP-сервер.",
        )
    except TimeoutError:
        connection.close()
        return _error_page(
            504,
            "Модуль не ответил вовремя",
            f"Модуль на порту {port} не ответил за {read_timeout:.0f} с.",
        )
    except (OSError, http.client.HTTPException) as e:
        connection.close()
        return _error_page(
            502,
            "Ошибка при обращении к модулю",
            f"{type(e).__name__}: {e}",
        )

    response_headers = {
        name: value
        for name, value in upstream.getheaders()
        if name.lower() not in _HOP_BY_HOP
        and name.lower() not in {"content-encoding", "content-length"}
    }
    response_headers["X-Accel-Buffering"] = "no"
    if streaming:
        response_headers.setdefault("Cache-Control", "no-cache")

    def generate():
        """Отдаёт тело кусками через read1 и закрывает соединение."""
        try:
            while True:
                # read1 отдаёт то, что уже пришло. read(n) ждал бы ровно n
                # байт и превратил поток в один кусок в конце.
                chunk = upstream.read1(CHUNK_SIZE)
                if not chunk:
                    break
                yield chunk
        except (OSError, http.client.HTTPException) as e:
            # Обрыв посреди потока: заголовки уже ушли, менять их нельзя.
            print(f"[proxy] обрыв потока от модуля: {type(e).__name__}: {e}", flush=True)
        finally:
            try:
                upstream.close()
            except Exception:
                pass
            try:
                connection.close()
            except Exception:
                pass

    return Response(
        generate(),
        status=upstream.status,
        headers=response_headers,
        direct_passthrough=True,
    )


def _error_page(status: int, title: str, detail: str) -> Response:
    """Понятная страница ошибки вместо пустого 500."""
    html = f"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8">
<title>{status}: {html_escape.escape(title)}</title>
<style>
  body {{ margin:0; padding:60px 20px; background:#0b1220; color:#e6edf3;
         font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; }}
  .box {{ max-width:620px; margin:0 auto; background:#16202f; border:1px solid #2d3b4e;
          border-radius:12px; padding:28px; }}
  h1 {{ margin:0 0 12px; font-size:1.4rem; color:#f63b3b; }}
  p {{ margin:0; color:#94a3b8; line-height:1.6; }}
</style></head>
<body><div class="box">
  <h1>{status} — {html_escape.escape(title)}</h1>
  <p>{html_escape.escape(detail)}</p>
</div></body></html>"""
    return Response(html, status=status, mimetype="text/html")
