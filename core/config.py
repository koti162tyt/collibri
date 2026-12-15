"""
Конфигурация раннера.

В conf.yaml лежит всё изменяемое: бренд панели, список модулей (git-ссылки)
и настройки супервизора. Файл кэшируется по mtime, поэтому правки применяются
без перезапуска панели.

Модуль объявляется в conf.yaml, а не в панели:
    modules:
      - key: my-bot
        repo: https://github.com/user/my-bot.git
        entry: bot.py          # необязательно, если есть module.yaml в репозитории
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONF_FILE = Path(os.getenv("BOT_CONF_FILE") or (ROOT / "conf.yaml"))

KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def key_from_location(location: str) -> str:
    """Имя модуля из ссылки на репозиторий.

    https://github.com/user/my-bot.git   → my-bot
    git@github.com:user/my-bot.git       → my-bot
    /home/user/projects/my_bot           → my-bot
    """
    text = (location or "").strip()
    if not text:
        return ""

    # Отрезаем хвосты страницы браузера.
    for tail in ("/tree/", "/blob/", "/commits/", "/releases", "/issues", "/pulls"):
        index = text.find(tail)
        if index != -1:
            text = text[:index]
            break

    text = text.rstrip("/").rstrip("\\")
    name = re.split(r"[/\\]", text)[-1]
    if name.endswith(".git"):
        name = name[:-4]

    # Приводим к безопасному виду: нижний регистр, допустимые символы.
    name = name.strip().lower()
    name = re.sub(r"[^a-z0-9._-]+", "-", name)
    name = re.sub(r"-{2,}", "-", name).strip("-._")

    return name[:64]

DEFAULT_BRAND = {
    "title": "Collibri",
    "subtitle": "Ядро для запуска спец модулей с веб-панелью управления",
}

DEFAULT_SUPERVISOR = {
    "delay": 3.0,
    "max_restarts": 5,
    "reset_after": 60.0,
}

_cache: dict[str, Any] = {"stamp": None, "conf": {}}


class ConfigError(RuntimeError):
    """Конфиг прочитан, но содержит недопустимое значение."""


def _stamp(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def load_conf() -> dict:
    """conf.yaml как словарь. Отсутствующий файл — пустой словарь."""
    stamp = _stamp(CONF_FILE)
    if stamp is not None and _cache["stamp"] == stamp:
        return _cache["conf"]

    conf: dict = {}
    try:
        with CONF_FILE.open("r", encoding="utf-8") as f:
            loaded = yaml.safe_load(f)
        if isinstance(loaded, dict):
            conf = loaded
        elif loaded is not None:
            raise ConfigError(
                f"{CONF_FILE.name}: ожидался словарь, получено {type(loaded).__name__}"
            )
    except FileNotFoundError:
        conf = {}
    except yaml.YAMLError as e:
        raise ConfigError(f"{CONF_FILE.name}: некорректный YAML — {e}") from e

    _cache["stamp"] = stamp
    _cache["conf"] = conf
    return conf


def _modules_dir() -> Path:
    """Каталог клонов модулей — внутри проекта, но не в git.

    Порядок: BOT_MODULES_DIR > modules_dir из conf.yaml > <repo>/modules.
    Каталог исключён из индекса через .gitignore, поэтому клоны модулей
    не попадают в коммиты ядра, хотя лежат ниже репозитория.
    """
    env_value = (os.getenv("BOT_MODULES_DIR") or "").strip()
    if env_value:
        return Path(env_value).expanduser().resolve()

    try:
        raw = load_conf().get("modules_dir")
    except ConfigError:
        raw = None
    if isinstance(raw, str) and raw.strip():
        return Path(raw.strip()).expanduser().resolve()

    return (ROOT / "modules").resolve()


MODULES_DIR = _modules_dir()

# Зависимости модулей ставим рядом с клонами, но отдельным каталогом:
# так их можно снести целиком, не трогая исходники.
DEPS_ROOT = MODULES_DIR.parent / "module-deps"


def brand() -> dict:
    cfg = load_conf().get("brand") or {}
    if not isinstance(cfg, dict):
        return dict(DEFAULT_BRAND)
    result = dict(DEFAULT_BRAND)
    for key in ("title", "subtitle"):
        value = cfg.get(key)
        if isinstance(value, str) and value.strip():
            result[key] = value.strip()
    return result


def _positive_float(value: Any, fallback: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    return number if number > 0 else fallback


def supervisor_config() -> dict:
    cfg = load_conf().get("supervisor") or {}
    if not isinstance(cfg, dict):
        cfg = {}
    max_restarts = cfg.get("max_restarts", DEFAULT_SUPERVISOR["max_restarts"])
    try:
        max_restarts = int(max_restarts)
    except (TypeError, ValueError):
        max_restarts = DEFAULT_SUPERVISOR["max_restarts"]
    if max_restarts < 0:
        max_restarts = DEFAULT_SUPERVISOR["max_restarts"]

    return {
        "delay": _positive_float(cfg.get("delay"), DEFAULT_SUPERVISOR["delay"]),
        "max_restarts": max_restarts,
        "reset_after": _positive_float(
            cfg.get("reset_after"), DEFAULT_SUPERVISOR["reset_after"]
        ),
    }


def server_config() -> dict:
    cfg = load_conf().get("server") or {}
    if not isinstance(cfg, dict):
        cfg = {}

    port = os.getenv("PORT") or cfg.get("port") or 8080
    try:
        port = int(port)
    except (TypeError, ValueError):
        port = 8080

    ping = cfg.get("self_ping_seconds", 600)
    try:
        ping = int(ping)
    except (TypeError, ValueError):
        ping = 600

    return {
        "port": port,
        # Render подставляет свой публичный адрес; SELF_URL — для остальных хостингов.
        "self_url": (os.getenv("RENDER_EXTERNAL_URL") or os.getenv("SELF_URL") or "").strip()
        or None,
        "self_ping_seconds": ping if ping > 0 else 0,
        "host": str(cfg.get("host") or "0.0.0.0"),
    }


# ============================================================
# МОДУЛИ
# ============================================================
class ModuleSpec:
    """Одно объявление модуля из conf.yaml.

    repo  — git-ссылка (https, ssh или git@host:path);
    path  — локальная папка для разработки, без git;
    entry — переопределение точки входа, иначе берётся из module.yaml репозитория.
    """

    __slots__ = (
        "key",
        "repo",
        "ref",
        "path",
        "entry",
        "name",
        "description",
        "sync",
        "enabled",
        "requirements",
        "env",
        "source_index",
    )

    def __init__(self, spec: dict, index: int) -> None:
        self.source_index = index

        self.repo = _opt_str(spec.get("repo"))
        self.path = _opt_str(spec.get("path"))
        if not self.repo and not self.path:
            raise ConfigError(f"modules[{index}]: нужен repo (git-ссылка) или path")
        if self.repo and self.path:
            raise ConfigError(f"modules[{index}]: repo и path взаимоисключающие")

        # key необязателен: если его нет, берём имя репозитория из ссылки.
        # Так в conf.yaml достаточно одной строки repo.
        key = str(spec.get("key") or "").strip()
        if not key:
            key = key_from_location(self.repo or self.path or "")
        if not KEY_RE.match(key):
            raise ConfigError(
                f"modules[{index}]: key={key!r} недопустим. "
                "Разрешены латиница в нижнем регистре, цифры, '.', '_', '-' (до 64 символов). "
                "Укажи key явно, если из ссылки имя не выводится."
            )
        self.key = key

        self.ref = _opt_str(spec.get("ref"))
        self.entry = _opt_str(spec.get("entry"))
        self.name = _opt_str(spec.get("name"))
        self.description = _opt_str(spec.get("description"))
        self.sync = spec.get("sync", True)
        self.sync = self.sync if isinstance(self.sync, bool) else True

        # enabled: false — единственный способ не запускать модуль по умолчанию.
        # Модуль, объявленный в conf.yaml, работает сразу: не нужно ничего
        # включать вручную ни в конфиге, ни в панели.
        self.enabled = spec.get("enabled", True)
        self.enabled = self.enabled if isinstance(self.enabled, bool) else True

        # Необязательный путь к requirements.txt внутри папки модуля.
        self.requirements = _opt_str(spec.get("requirements"))

        env = spec.get("env") or {}
        self.env = (
            {str(k): str(v) for k, v in env.items()}
            if isinstance(env, dict)
            else {}
        )

    @property
    def location(self) -> str:
        return self.repo or self.path or ""

    @property
    def is_git(self) -> bool:
        return bool(self.repo)

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "repo": self.repo,
            "path": self.path,
            "ref": self.ref,
            "entry": self.entry,
            "name": self.name,
            "description": self.description,
            "sync": self.sync,
            "enabled": self.enabled,
            "requirements": self.requirements,
        }


def save_enabled(keys: list[str]) -> None:
    """Сохраняет набор включённых модулей поверх conf.yaml.

    На free Render диск эфемерный: файл переживает работу процесса, но не
    деплой и не засыпание. Источник истины при старте — переменная окружения
    MODULES_ENABLED (см. apply_enabled_env), это лишь кэш текущего состояния.
    """
    with CONF_FILE.open("r", encoding="utf-8") as f:
        conf = yaml.safe_load(f) or {}
    if not isinstance(conf, dict):
        raise ConfigError(f"{CONF_FILE.name}: ожидался словарь")

    entries = conf.get("modules")
    if not isinstance(entries, list):
        raise ConfigError("conf.yaml: modules должен быть списком")

    want = set(keys)
    for index, item in enumerate(entries):
        if not isinstance(item, dict):
            continue
        # Ключ может быть не задан явно: тогда он выводится из ссылки, как
        # в module_specs(). Берём тот же способ, иначе переключение в панели
        # не находит модуль и молча ставит enabled: false всем.
        key = str(item.get("key") or "").strip()
        if not key:
            location = _opt_str(item.get("repo")) or _opt_str(item.get("path")) or ""
            key = key_from_location(location)
            if not key and "repo" in item:
                key = key_from_location(str(item.get("repo") or ""))
        item["enabled"] = key in want

    tmp = CONF_FILE.with_suffix(CONF_FILE.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        yaml.safe_dump(conf, f, allow_unicode=True, sort_keys=False, default_flow_style=False)
    tmp.replace(CONF_FILE)

    _cache["stamp"] = None  # следующий load_conf перечитает файл


def _opt_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def module_specs() -> list[ModuleSpec]:
    """Все объявленные модули. Дубликаты ключей — ошибка конфига."""
    raw = load_conf().get("modules") or []
    if not isinstance(raw, list):
        raise ConfigError("conf.yaml: modules должен быть списком")

    specs: list[ModuleSpec] = []
    seen: dict[str, int] = {}
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ConfigError(f"modules[{index}]: ожидался словарь, получено {type(item).__name__}")
        spec = ModuleSpec(item, index)
        if spec.key in seen:
            raise ConfigError(
                f"modules[{index}]: ключ {spec.key!r} уже занят в modules[{seen[spec.key]}]"
            )
        seen[spec.key] = index
        specs.append(spec)
    return specs


def panel_url() -> str:
    """Адрес панели для модулей: куда обращаться к шине взаимодействия.

    Модули живут на той же машине, поэтому по умолчанию loopback и порт
    панели. На хостинге с публичным адресом берём его, если задан.
    """
    explicit = (os.getenv("PANEL_URL") or "").strip()
    if explicit:
        return explicit.rstrip("/")

    public = (os.getenv("RENDER_EXTERNAL_URL") or os.getenv("SELF_URL") or "").strip()
    if public:
        return public.rstrip("/")

    server = server_config()
    return f"http://127.0.0.1:{server['port']}"


def internal_link_token() -> str:
    """Внутренний токен шины.

    Один и тот же для панели и её модулей: панель генерирует его при
    старте, если не задан в окружении, и передаёт модулям. Отдельный от
    ADMIN_TOKEN_*: модуль не должен уметь управлять панелью.
    """
    from . import link

    return link.internal_token()


def update_interval() -> float:
    """Как часто проверять обновления модулей в git. 0 — выключить."""
    raw = (os.getenv("MODULES_UPDATE_INTERVAL") or "").strip()
    if raw:
        try:
            value = float(raw)
            return value if value >= 0 else 0.0
        except ValueError:
            pass

    cfg = load_conf().get("updates") or {}
    if isinstance(cfg, dict):
        value = cfg.get("check_interval")
        try:
            number = float(value)
            if number >= 0:
                return number
        except (TypeError, ValueError):
            pass

    return 300.0


def auto_update() -> bool:
    """Подтягивать обновления автоматически, без нажатия кнопки."""
    raw = (os.getenv("MODULES_AUTOUPDATE") or "").strip().lower()
    if raw in ("1", "true", "yes", "да"):
        return True
    if raw in ("0", "false", "no", "нет"):
        return False

    cfg = load_conf().get("updates") or {}
    if isinstance(cfg, dict):
        value = cfg.get("auto_apply")
        if isinstance(value, bool):
            return value

    return False


def enabled_specs(specs: list[ModuleSpec] | None = None) -> list[ModuleSpec]:
    """Модули, которые должны работать: все объявленные с enabled != false."""
    items = module_specs() if specs is None else specs
    return [spec for spec in items if spec.enabled]


# ============================================================
# СОСТОЯНИЕ ВКЛЮЧЁННЫХ МОДУЛЕЙ (переживает эфемерный диск)
# ============================================================
def parse_modules_enabled(value: str | None) -> list[str] | None:
    """Разбирает MODULES_ENABLED: "alpha,beta" → ["alpha", "beta"].

    Пустая строка — валидное значение: ни один модуль не включён.
    None означает «переменная не задана».
    """
    if value is None:
        return None
    return [part.strip() for part in value.replace(";", ",").split(",") if part.strip()]


ALL_KEYWORDS = frozenset({"all", "*", "все"})


def env_enabled_keys() -> list[str] | None:
    """Набор включённых модулей из окружения. None — переменная не задана."""
    return parse_modules_enabled(os.getenv("MODULES_ENABLED"))


def _expand_all(keys: list[str], declared: list[str]) -> list[str]:
    """Раскрывает "all,-gamma" в конкретный список ключей.

    all  — все объявленные модули;
    -key — исключить модуль;
    key  — включить модуль.

    Если заданы только исключения ("-gamma"), считаем что имелось в виду
    «все, кроме перечисленных» — это естественное чтение такой записи.
    """
    has_all = any(key.lower() in ALL_KEYWORDS for key in keys)
    excluded = {key[1:].strip() for key in keys if key.startswith("-") and len(key) > 1}
    explicit = [
        key for key in keys
        if not key.startswith("-") and key.lower() not in ALL_KEYWORDS
    ]

    if has_all:
        return [key for key in declared if key not in excluded]

    # Только исключения ("-gamma") читаются как «все, кроме перечисленных».
    if not explicit and excluded:
        return [key for key in declared if key not in excluded]

    # Пустое значение — «не включать ничего», а не «включить всё».
    return [key for key in explicit if key not in excluded]


def apply_enabled_env() -> list[str] | None:
    """Применяет MODULES_ENABLED к conf.yaml при старте процесса.

    Free Render пересоздаёт диск при каждом деплое и засыпании, поэтому всё,
    что панель записала в conf.yaml, там не выживает. Переменная окружения
    живёт в настройках сервиса, поэтому именно она задаёт исходный набор
    включённых модулей. Если переменная не задана, conf.yaml не трогаем.
    """
    keys = env_enabled_keys()
    if keys is None:
        return None

    try:
        declared = [spec.key for spec in module_specs()]
    except ConfigError:
        return keys

    resolved = _expand_all(keys, declared)

    unknown = [key for key in resolved if key not in declared]
    if unknown:
        raise ConfigError(
            "MODULES_ENABLED ссылается на модули, которых нет в conf.yaml: "
            + ", ".join(sorted(unknown))
            + f". Объявлены: {', '.join(sorted(declared)) or '—'}"
        )

    try:
        save_enabled(resolved)
    except (ConfigError, OSError) as e:
        print(f"[config] MODULES_ENABLED не применён: {e}", flush=True)
    return resolved


def enabled_state_source() -> str:
    """Откуда взят набор включённых модулей — для панели и логов."""
    keys = env_enabled_keys()
    if keys is None:
        return "conf"
    if any(key.lower() in ALL_KEYWORDS for key in keys):
        return "env-all"
    return "env"
