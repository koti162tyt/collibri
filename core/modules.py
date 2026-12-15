"""
Реестр модулей: синхронизация git-репозиториев и запуск точки входа.

Модуль — это отдельный проект, объявленный в conf.yaml ссылкой на git.
Раннер не знает заранее, что внутри: он клонирует репозиторий в каталог
modules/ внутри проекта и запускает точку входа отдельным процессом.
Каталог исключён из git, поэтому клоны не попадают в коммиты ядра.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import yaml

from . import config

MANIFEST_NAME = "module.yaml"
REQUIREMENTS_NAME = "requirements.txt"
DEPS_DIR_NAME = ".deps"          # сюда ставим зависимости модуля
GIT_TIMEOUT = 300
PIP_TIMEOUT = 600


class ModuleError(RuntimeError):
    """Модуль нельзя синхронизировать или запустить."""


# Выданные модулям локальные порты: key → port.
_port_lock = threading.Lock()
_port_assignments: dict[str, int] = {}


def repo_url_is_safe(url: str) -> bool:
    """Ссылка не должна начинаться с '-' и не должна ломать аргументы git."""
    text = url.strip()
    if not text or text.startswith("-"):
        return False
    allowed = ("https://", "http://", "ssh://", "git://", "git@", "file://")
    if text.startswith(allowed):
        return True
    # Локальный путь к существующему репозиторию.
    return Path(text).exists()


# Хвосты, которые попадают при копировании адреса из браузера:
# .../repo/tree/main, .../repo/blob/main/x.py, .../repo/
_BROWSER_TAIL = ("/tree/", "/blob/", "/commits/", "/releases", "/issues", "/pulls")


def normalize_repo_url(url: str) -> str:
    """Приводит ссылку из адресной строки к виду, который понимает git.

    GitHub-страница репозитория открывается как https://github.com/u/r/tree/main —
    git clone по такой ссылке падает. Здесь хвост отрезается, лишние «/»
    убираются, а суффикс .git добавляется для http(s), если его нет.
    """
    text = (url or "").strip()
    if not text:
        return text

    # git@ и ssh:// оставляем как есть: там своя форма для git.
    if text.startswith(("git@", "ssh://", "git://", "file://")):
        return text

    for tail in _BROWSER_TAIL:
        index = text.find(tail)
        if index != -1:
            text = text[:index]
            break

    text = text.rstrip("/")

    if text.startswith(("http://", "https://")) and not text.endswith(".git"):
        text += ".git"

    return text


def _git(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"     # никогда не ждать ввода пароля
    env["GCM_INTERACTIVE"] = "never"
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
            env=env,
            check=False,
        )
    except FileNotFoundError as e:
        raise ModuleError("git не установлен в системе") from e
    except subprocess.TimeoutExpired as e:
        raise ModuleError(f"git не ответил за {GIT_TIMEOUT}s") from e


def _clone_url(spec: config.ModuleSpec) -> str:
    url = normalize_repo_url(spec.location)
    if not repo_url_is_safe(url):
        raise ModuleError(
            f"{spec.key}: ссылка {spec.location!r} отклонена — разрешены https, ssh, git@ и локальные пути"
        )
    return url


def module_dir(spec: config.ModuleSpec) -> Path:
    """Папка модуля: modules/<key> внутри проекта, либо указанный path."""
    if spec.path:
        return Path(spec.path).expanduser().resolve()
    return config.MODULES_DIR / spec.key


def local_revision(spec: config.ModuleSpec) -> str | None:
    """Коммит, на котором сейчас стоит локальная копия модуля."""
    dest = module_dir(spec)
    if not (dest / ".git").exists():
        return None
    result = _git(["rev-parse", "HEAD"], cwd=dest)
    if result.returncode != 0:
        return None
    return (result.stdout or "").strip() or None


def remote_revision(spec: config.ModuleSpec) -> tuple[str | None, str | None]:
    """Коммит, на который указывает ветка в удалённом репозитории.

    Спрашиваем git ls-remote: это дешевле полного fetch и не трогает
    локальную копию, поэтому подходит для периодической проверки.
    Возвращает (ревизия, ошибка).
    """
    if not spec.is_git:
        return None, None

    try:
        url = _clone_url(spec)
    except ModuleError as e:
        return None, str(e)

    # Спрашиваем конкретную ветку, если она задана, иначе HEAD по умолчанию.
    branch = spec.ref or "HEAD"
    result = _git(["ls-remote", url, branch])
    if result.returncode != 0:
        return None, _git_error(result, "не удалось проверить обновления")

    for line in (result.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == branch:
            return parts[0], None

    # HEAD приходит одной строкой без имени ветки.
    if branch == "HEAD":
        for line in (result.stdout or "").splitlines():
            parts = line.split()
            if parts:
                return parts[0], None

    return None, None


def sync(spec: config.ModuleSpec) -> dict:
    """Клонирует или обновляет модуль. Возвращает отчёт об операции."""
    dest = module_dir(spec)
    report: dict[str, Any] = {
        "key": spec.key,
        "dir": str(dest),
        "action": None,
        "error": None,
        "revision": None,
        "previous": None,
        "changed": False,
    }

    if not spec.is_git:
        if not dest.is_dir():
            report["error"] = f"path не найден: {dest}"
        else:
            report["action"] = "path"
        return report

    url = _clone_url(spec)

    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        args = ["clone", "--depth", "1"]
        if spec.ref:
            args += ["--branch", spec.ref]
        args += [url, str(dest)]
        result = _git(args)
        if result.returncode != 0:
            shutil.rmtree(dest, ignore_errors=True)
            report["error"] = _git_error(result, f"не удалось клонировать {url}")
            return report
        report["action"] = "cloned"
        report["changed"] = True
        report["revision"] = local_revision(spec)
        return report

    if not (dest / ".git").exists():
        report["error"] = (
            f"{dest} занята содержимым, которое не является git-репозиторием; "
            "убери папку или укажи другой key"
        )
        return report

    before = local_revision(spec)
    report["previous"] = before

    if not spec.sync:
        report["action"] = "skipped"
        report["revision"] = before
        return report

    fetch_args = ["fetch", "--depth", "1", "origin"]
    if spec.ref:
        fetch_args.append(spec.ref)
    fetched = _git(fetch_args, cwd=dest)
    if fetched.returncode != 0:
        report["error"] = _git_error(fetched, "не удалось получить обновления")
        report["revision"] = before
        return report

    # Сравниваем с принесённым коммитом: если он тот же, перезаписывать
    # нечего и ModuleManager не станет зря перезапускать рабочий модуль.
    incoming = _git(["rev-parse", "FETCH_HEAD"], cwd=dest)
    incoming_sha = (incoming.stdout or "").strip() if incoming.returncode == 0 else None

    if before and incoming_sha and before == incoming_sha:
        report["action"] = "up-to-date"
        report["revision"] = before
        return report

    reset = _git(["reset", "--hard", "FETCH_HEAD"], cwd=dest)
    if reset.returncode != 0:
        report["error"] = _git_error(reset, "не удалось переключиться на полученный коммит")
        report["revision"] = before
        return report

    after = local_revision(spec)
    report["action"] = "updated"
    report["revision"] = after
    report["changed"] = bool(before != after)
    return report


def _git_error(result: subprocess.CompletedProcess, prefix: str) -> str:
    detail = (result.stderr or result.stdout or "").strip()
    if detail:
        return f"{prefix}: {detail.splitlines()[-1]}"
    return f"{prefix} (код {result.returncode})"


# ============================================================
# ЗАВИСИМОСТИ МОДУЛЯ
# ============================================================
def deps_dir(spec: config.ModuleSpec) -> Path:
    """Каталог, куда ставятся зависимости модуля (не в общий site-packages)."""
    return config.DEPS_ROOT / spec.key


def requirements_path(spec: config.ModuleSpec) -> Path | None:
    """requirements.txt модуля: явно указанный в conf.yaml или в корне папки."""
    if spec.requirements:
        candidate = (module_dir(spec) / spec.requirements).resolve()
        root = module_dir(spec).resolve()
        if candidate != root and root not in candidate.parents:
            raise ModuleError(f"{spec.key}: requirements {spec.requirements!r} вне папки модуля")
        return candidate if candidate.is_file() else None

    default = module_dir(spec) / REQUIREMENTS_NAME
    return default if default.is_file() else None


def _pip(args: list[str]) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env["PIP_NO_INPUT"] = "1"
    try:
        return subprocess.run(
            [sys.executable, "-m", "pip", *args],
            capture_output=True,
            text=True,
            timeout=PIP_TIMEOUT,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired as e:
        raise ModuleError(f"pip не ответил за {PIP_TIMEOUT}s") from e


def install_deps(spec: config.ModuleSpec, force: bool = False) -> dict:
    """Ставит зависимости модуля в его собственный каталог.

    На free Render диск эфемерный, поэтому после клона зависимости надо
    поставить заново. Изоляция по каталогу (--target) не даёт модулям
    перетирать пакеты друг друга и зависимости самого раннера.
    """
    report: dict[str, Any] = {"key": spec.key, "action": None, "error": None, "packages": 0}

    try:
        req = requirements_path(spec)
    except ModuleError as e:
        report["error"] = str(e)
        return report

    if req is None:
        report["action"] = "none"
        return report

    target = deps_dir(spec)
    marker = target / ".installed"
    stamp = _stamp_of(req)
    if not force and marker.is_file():
        try:
            if marker.read_text(encoding="utf-8").strip() == stamp:
                report["action"] = "cached"
                return report
        except OSError:
            pass

    target.mkdir(parents=True, exist_ok=True)
    result = _pip(["install", "--upgrade", "--target", str(target), "-r", str(req)])
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        report["error"] = "pip install не удался: " + (detail.splitlines()[-1] if detail else str(result.returncode))
        return report

    try:
        marker.write_text(stamp, encoding="utf-8")
    except OSError:
        pass

    report["action"] = "installed"
    return report


def _stamp_of(path: Path) -> str:
    try:
        st = path.stat()
        return f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return "0:0"


def deps_pythonpath(spec: config.ModuleSpec) -> str | None:
    """PYTHONPATH для запуска модуля с его собственными зависимостями."""
    target = deps_dir(spec)
    return str(target) if target.is_dir() else None


# ============================================================
# ПОДСТАНОВКА ПЕРЕМЕННЫХ
# ============================================================
_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand_env(value: str) -> tuple[str, list[str]]:
    """Подставляет ${VAR} из окружения раннера.

    Возвращает (значение, список незаданных имён). Незаданная переменная
    превращается в пустую строку: пустое значение модуль хотя бы явно
    отвергнет, а литерал "${VAR}" ошибочно принимает за токен.
    """
    missing: list[str] = []
    if not isinstance(value, str) or "${" not in value:
        return value, missing

    def replace(match: re.Match) -> str:
        name = match.group(1)
        resolved = os.getenv(name)
        if resolved is None:
            missing.append(name)
            return ""
        return resolved

    return _ENV_REF.sub(replace, value), missing


def expand_env_map(env: dict) -> tuple[dict, list[str]]:
    """Подставляет ${...} во всех значениях словаря окружения."""
    result: dict[str, str] = {}
    missing: list[str] = []
    for key, value in env.items():
        resolved, absent = _expand_env(str(value))
        result[key] = resolved
        missing.extend(absent)
    return result, sorted(set(missing))


# ============================================================
# ОБЪЯВЛЕНИЕ ПЕРЕМЕННЫХ МОДУЛЕМ
# ============================================================
# Модуль сам говорит, что ему нужно, в module.yaml:
#
#   env:
#     DISCORD_TOKEN: {required: true, description: "токен бота"}
#     LOG_LEVEL:     {default: "info"}
#     HEALTH_PORT:   "off"          # короткая форма: значение как есть
#
# Раннер принимает оба вида. Обязательная переменная без значения —
# ошибка запуска с указанием имени, а не молчаливый пустой токен.

class EnvRequirement:
    """Одно требование модуля к окружению."""

    __slots__ = ("name", "value", "required", "default", "description", "secret")

    def __init__(self, name: str, spec) -> None:
        self.name = name
        self.description = ""
        self.required = False
        self.secret = False
        self.default: str | None = None
        self.value: str | None = None

        if isinstance(spec, dict):
            self.description = str(spec.get("description") or "").strip()
            self.required = bool(spec.get("required", False))
            self.secret = bool(spec.get("secret", False))

            default = spec.get("default")
            if default is not None:
                self.default = str(default)

            value = spec.get("value")
            if value is not None:
                self.value = str(value)
        elif spec is not None:
            self.value = str(spec)

    def resolve(self, environ: dict[str, str]) -> tuple[str | None, bool]:
        """Итоговое значение и признак «не нашлось».

        Приоритет: значение из манифеста (с подстановкой ${...}) →
        переменная окружения раннера → default из манифеста.
        """
        if self.is_pattern:
            # Шаблон tg_bot_*: «нашлось» означает, что существует хотя бы
            # одна переменная с этим префиксом.
            matched = _match_env(environ, self.prefix)
            if not matched:
                return None, True
            return ", ".join(sorted(matched)), False

        if self.value is not None:
            resolved, absent = _expand_env(self.value)
            if not absent:
                return resolved, False

        from_env = (environ.get(self.name) or "").strip()
        if from_env:
            return from_env, False

        if self.default is not None:
            return self.default, False

        return None, True

    @property
    def is_pattern(self) -> bool:
        """true, если имя — шаблон с «*», например tg_bot_*.

        Тогда это не одна переменная, а префикс: ядро подставит все
        переменные окружения, имена которых начинаются с tg_bot_.
        """
        return self.name.endswith("*") and len(self.name) > 1

    @property
    def prefix(self) -> str:
        return self.name[:-1] if self.is_pattern else ""

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "required": self.required,
            "secret": self.secret,
            "description": self.description,
            "default": self.default,
            "has_value": self.value is not None,
            "pattern": self.is_pattern,
        }


def _match_env(environ: dict[str, str], prefix: str) -> dict[str, str]:
    """Переменные окружения с указанным префиксом.

    Сравнение без учёта регистра: на Windows имена всё равно хранятся в
    верхнем регистре (TG_BOT_TOKEN), а в манифесте удобнее писать tg_bot_*.
    Пустые значения не считаются: переменная есть, но токена в ней нет.
    """
    low = prefix.lower()
    return {
        key: value
        for key, value in environ.items()
        if isinstance(value, str)
        and key.lower().startswith(low)
        and value.strip()
    }


def env_requirements(manifest: dict) -> list[EnvRequirement]:
    """Разбирает секцию env манифеста в список требований."""
    raw = manifest.get("env")
    if not isinstance(raw, dict):
        return []
    return [EnvRequirement(str(name), spec) for name, spec in raw.items()]


def requirements_report(manifest: dict, environ: dict[str, str] | None = None) -> dict:
    """Что модуль просит, что найдено и чего не хватает.

    Возвращает готовый отчёт для панели: имя, нужно ли обязательно,
    есть ли значение и человеческое описание.
    """
    environ = os.environ if environ is None else environ
    reqs = env_requirements(manifest)

    found, missing, required_missing, resolved = [], [], [], {}
    for req in reqs:
        value, absent = req.resolve(environ)
        if absent:
            missing.append(req.name)
            if req.required:
                required_missing.append(req.name)
            continue
        found.append(req.name)
        resolved[req.name] = value

    return {
        "declared": [req.to_dict() for req in reqs],
        "found": found,
        "missing": missing,
        "required_missing": required_missing,
        "resolved": resolved,
    }


def read_manifest(directory: Path) -> dict:
    path = directory / MANIFEST_NAME
    try:
        with path.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except FileNotFoundError:
        return {}
    except yaml.YAMLError as e:
        raise ModuleError(f"{path.name}: некорректный YAML — {e}") from e
    return data if isinstance(data, dict) else {}


def _entry_from_manifest(manifest: dict) -> str | None:
    for field in ("entry", "main", "script"):
        value = manifest.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


# ============================================================
# ИМЯ И ОПИСАНИЕ ИЗ РЕПОЗИТОРИЯ
# ============================================================
README_CANDIDATES = ("README.md", "readme.md", "README.MD", "README.rst", "README", "README.txt")
DESCRIPTION_LIMIT = 300

# Служебные строки, которые не годятся в описание.
_BADGE_LINE = re.compile(r"^\s*[\[!<]")


def repo_display_name(spec: config.ModuleSpec) -> str:
    """Человеческое имя модуля из названия репозитория.

    my-bot  → My Bot
    my_bot  → My Bot
    vrngbot → vrngbot   (без разделителей не гадаем)
    """
    base = config.key_from_location(spec.location) or spec.key
    if "-" in base or "_" in base:
        parts = re.split(r"[-_]+", base)
        return " ".join(part[:1].upper() + part[1:] for part in parts if part)
    return base


def _strip_markdown(text: str) -> str:
    """Убирает разметку, чтобы описание читалось в панели."""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)        # картинки
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)     # ссылки → текст
    text = re.sub(r"`([^`]*)`", r"\1", text)                 # инлайн-код
    text = re.sub(r"(\*\*|__)(.+?)\1", r"\2", text)          # жирный
    text = re.sub(r"(\*|_)(.+?)\1", r"\2", text)             # курсив
    text = re.sub(r"</?[a-zA-Z][^>]*>", "", text)            # html-теги
    return text.strip()


def readme_summary(spec: config.ModuleSpec, limit: int = DESCRIPTION_LIMIT) -> str:
    """Первое осмысленное предложение или абзац из README модуля.

    Пропускает заголовки верхнего уровня, бейджи, html и пустые строки:
    в описание попадает обычный текст, который что-то говорит о модуле.
    """
    directory = module_dir(spec)
    if not directory.is_dir():
        return ""

    readme = None
    for candidate in README_CANDIDATES:
        path = directory / candidate
        if path.is_file():
            readme = path
            break
    if readme is None:
        return ""

    try:
        raw = readme.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""

    paragraph: list[str] = []
    for line in raw.splitlines():
        stripped = line.strip()

        if stripped.startswith("#"):
            # Заголовок: если это просто название проекта — пропускаем,
            # но он же разрывает уже начатый абзац.
            if paragraph:
                break
            continue

        if not stripped:
            if paragraph:
                break
            continue

        if _BADGE_LINE.match(stripped):
            continue
        if stripped.startswith(("---", "===", "```", ">", "|")):
            continue
        if stripped.startswith(("<", "<!--")):
            continue

        paragraph.append(_strip_markdown(stripped))

    text = " ".join(part for part in paragraph if part).strip()
    if not text:
        return ""

    # Обрезаем по границе предложения, если она есть рядом с лимитом.
    if len(text) > limit:
        cut = text[:limit]
        for sep in (". ", "! ", "? "):
            index = cut.rfind(sep)
            if index > limit * 0.5:
                return cut[: index + 1].strip()
        return cut.rstrip() + "…"

    return text


def find_entry(spec: config.ModuleSpec) -> tuple[str, dict]:
    """Точка входа из conf.yaml, иначе из module.yaml. Проверяет границы папки."""
    directory = module_dir(spec)
    if not directory.is_dir():
        raise ModuleError(f"{spec.key}: папка модуля не найдена — {directory}")

    manifest = read_manifest(directory)
    entry = spec.entry or _entry_from_manifest(manifest)
    if not entry:
        raise ModuleError(
            f"{spec.key}: не задана точка входа. Укажи modules[].entry в conf.yaml "
            f"или положи {MANIFEST_NAME} с полем entry в корень репозитория"
        )

    target = (directory / entry).resolve()
    root = directory.resolve()
    if target != root and root not in target.parents:
        raise ModuleError(f"{spec.key}: entry {entry!r} выходит за пределы папки модуля")
    if not target.is_file():
        raise ModuleError(f"{spec.key}: entry {entry!r} не найден в {directory}")
    return str(target), manifest


def _ports_file() -> Path:
    """Файл с закреплёнными портами модулей.

    Порты держим на диске, а не только в памяти: панель и процесс запуска
    модуля — разные процессы, и порт должен быть одним и тем же. Файл
    переживает перезапуск панели, поэтому ссылки на интерфейсы не меняются.
    """
    return config.MODULES_DIR.parent / "module-ports.json"


def _load_ports() -> dict[str, int]:
    try:
        raw = _ports_file().read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): int(v) for k, v in data.items() if isinstance(v, int)}


def _save_ports(ports: dict[str, int]) -> None:
    try:
        path = _ports_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(ports, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def reserve_local_port(key: str) -> int:
    """Выделяет локальный порт 127.0.0.1 для HTTP модуля.

    Порт закрепляется за модулем в файле, чтобы при перезапуске и панели,
    и модуля он оставался тем же. Слушается только loopback — внешний
    порт панели не занимается.
    """
    with _port_lock:
        stored = _load_ports()

        known = _port_assignments.get(key) or stored.get(key)
        if known is not None and _port_free(known):
            _port_assignments[key] = known
            return known

        for _ in range(200):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.bind(("127.0.0.1", 0))
                candidate = probe.getsockname()[1]
            if _port_free(candidate):
                _port_assignments[key] = candidate
                stored[key] = candidate
                _save_ports(stored)
                return candidate

    raise ModuleError(f"{key}: не удалось найти свободный локальный порт")


def _port_free(port: int) -> bool:
    """Свободен ли порт на loopback прямо сейчас."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def release_local_port(key: str) -> None:
    """Забывает порт модуля: при следующем запуске можно взять другой."""
    with _port_lock:
        _port_assignments.pop(key, None)
        stored = _load_ports()
        if key in stored:
            stored.pop(key, None)
            _save_ports(stored)


def local_port(key: str) -> int | None:
    """Порт, выданный модулю, если он просил веб-интерфейс.

    Читается и из памяти процесса запуска модуля, и с диска — чтобы панель,
    работающая отдельным процессом, видела тот же порт.
    """
    with _port_lock:
        known = _port_assignments.get(key)
        if known is not None:
            return known
        return _load_ports().get(key)


# ============================================================
# ЗАВИСИМОСТИ МЕЖДУ МОДУЛЯМИ
# ============================================================
def module_dependencies(manifest: dict) -> tuple[list[str], list[str]]:
    """Читает зависимости модуля из манифеста.

    requires — обязательные соседи: без них модуль не запускается.
    recommends — желательные: без них модуль работает, но в панели видно
    предупреждение.

    Оба поля могут быть списком или строкой через запятую:
        requires: [alpha, beta]
        recommends: gamma
    """
    def _read(name: str) -> list[str]:
        raw = manifest.get(name)
        if raw is None:
            return []
        if isinstance(raw, str):
            items = raw.replace(";", ",").split(",")
        elif isinstance(raw, (list, tuple, set)):
            items = list(raw)
        else:
            return []
        return [str(item).strip() for item in items if str(item).strip()]

    return _read("requires"), _read("recommends")


def missing_dependencies(
    manifest: dict,
    declared: list[str],
    running: list[str],
    key: str | None = None,
) -> dict:
    """Каких соседей не хватает модулю.

    declared — все объявленные в conf.yaml ключи;
    running — те, что прямо сейчас работают.
    """
    requires, recommends = module_dependencies(manifest)

    def _absent(items: list[str]) -> list[str]:
        # Модуль не может зависеть сам от себя: такой ключ игнорируем.
        return [
            item for item in items
            if item != key and (item not in declared or item not in running)
        ]

    return {
        "requires": [k for k in requires if k != key],
        "recommends": [k for k in recommends if k != key],
        "missing_requires": _absent(requires),
        "missing_recommends": _absent(recommends),
    }


def launch_spec(spec: config.ModuleSpec) -> dict:
    """Всё, что нужно супервизору: файл, рабочий каталог, подпись, env."""
    entry_path, manifest = find_entry(spec)
    directory = module_dir(spec)

    workdir = directory
    manifest_workdir = manifest.get("working_dir")
    if isinstance(manifest_workdir, str) and manifest_workdir.strip():
        candidate = (directory / manifest_workdir.strip()).resolve()
        root = directory.resolve()
        if candidate == root or root in candidate.parents:
            workdir = candidate

    name = spec.name
    if not name:
        value = manifest.get("name")
        name = value.strip() if isinstance(value, str) and value.strip() else ""

    description = spec.description
    if not description:
        value = manifest.get("description")
        description = value.strip() if isinstance(value, str) and value.strip() else ""

    # Ни имени, ни описания может не быть в конфиге и манифесте: тогда имя
    # берём из названия репозитория, описание — из README.
    if not name:
        name = repo_display_name(spec)
    if not description:
        description = readme_summary(spec)

    # Модуль сам объявляет, что ему нужно: env в module.yaml. Значения вида
    # ${VAR} подставляются из окружения раннера, default берётся из манифеста.
    env, missing_env, required_missing = _build_env(spec, manifest)

    # Объявленные зависимости от соседних модулей. Наличие модуля в conf.yaml
    # менеджер проверяет сам; здесь только читаем списки.
    requires, recommends = module_dependencies(manifest)

    if required_missing:
        raise ModuleError(
            f"{spec.key}: модуль требует переменные окружения, которых нет: "
            + ", ".join(required_missing)
            + ". Задай их в окружении панели (на Render — в Environment)."
        )

    # Порядок в PYTHONPATH: сначала собственные зависимости модуля, затем
    # корень раннера (там core), затем унаследованное окружение.
    paths = []
    deps = deps_pythonpath(spec)
    if deps:
        paths.append(deps)
    paths.append(str(config.ROOT))
    if env.get("PYTHONPATH"):
        paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(paths)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    # PYTHONPATH идёт ПОСЛЕ site-packages, поэтому системный flask мог
    # подхватиться раньше модульного, а werkzeug — наоборот: получалась
    # смесь двух версий и ImportError при импорте. Запускаем модуль с
    # изолированным site: свои пакеты первыми, чужие версии не мешают.
    if deps:
        env["PYTHONNOUSERSITE"] = "1"
        env["PANEL_DEPS_DIR"] = deps

    # Модуль не открывает порт наружу: единственный внешний порт держит
    # панель. Если модулю нужны свои HTTP-пути, он слушает ЛОКАЛЬНО на
    # 127.0.0.1 выделенного порта, а панель проксирует запросы к нему.
    route = str(manifest.get("web_path") or "").strip()
    route = "/" + route.strip("/") if route.strip("/") else ""

    env["PANEL_MODULE_KEY"] = spec.key
    env["PANEL_PUBLIC_PATH"] = route
    # Модуль сам объявляет, нужен ли ему локальный порт.
    env["PANEL_MODULE_HOST"] = "127.0.0.1"

    # Адрес шины взаимодействия и внутренний токен. По ним модуль зовёт
    # соседей и публикует события через панель — админских токенов он не
    # получает и управлять панелью не может.
    env["PANEL_URL"] = config.panel_url()
    env["PANEL_INTERNAL_TOKEN"] = config.internal_link_token()

    if manifest.get("web"):
        port = reserve_local_port(spec.key)
        env["PANEL_MODULE_PORT"] = str(port)

    return {
        "key": spec.key,
        "entry": entry_path,
        "workdir": str(workdir),
        "name": name,
        "description": description,
        "env": env,
        "missing_env": missing_env,
        "required_missing": required_missing,
        "web_path": route,
        "web": bool(manifest.get("web")),
        # public: true — прокси панели отдаёт модуль без админского токена.
        # Нужно шлюзам, к которым ходят внешние клиенты со своей
        # авторизацией: OpenAI-совместимые API, вебхуки.
        "public": bool(manifest.get("public")),
        # Зависимости от соседних модулей: менеджер ждёт их перед запуском.
        "requires": requires,
        "recommends": recommends,
    }


def _build_env(spec: config.ModuleSpec, manifest: dict) -> tuple[dict, list[str], list[str]]:
    """Собирает окружение процесса из объявлений модуля.

    Источники по возрастанию приоритета: default из манифеста → переменная
    окружения раннера → значение, заданное в conf.yaml. Обязательные
    переменные без значения возвращаются отдельным списком: решение,
    запускать ли модуль, принимает вызывающий код.
    """
    environ = {k: v for k, v in os.environ.items() if isinstance(v, str)}

    env: dict[str, str] = {}
    missing: list[str] = []
    required_missing: list[str] = []

    # 1. Всё, что модуль объявил в module.yaml.
    for req in env_requirements(manifest):
        if req.is_pattern:
            # tg_bot_*: отдаём модулю ВСЕ переменные с этим префиксом
            # целиком, а не только их имена. Сколько ботов будет —
            # заранее неизвестно, поэтому захват по префиксу.
            matched = _match_env(environ, req.prefix)
            if not matched:
                missing.append(req.name)
                if req.required:
                    required_missing.append(req.name)
                continue
            env.update(matched)
            continue

        value, absent = req.resolve(environ)
        if absent:
            missing.append(req.name)
            if req.required:
                required_missing.append(req.name)
            continue
        env[req.name] = value if value is not None else ""

    # 2. Явные значения из conf.yaml — самый высокий приоритет.
    #    Объявление в манифесте остаётся, но значение перекрывается.
    conf_env, conf_missing = expand_env_map(spec.env)
    env.update(conf_env)
    for name in conf_missing:
        if name not in missing:
            missing.append(name)

    return env, sorted(set(missing)), sorted(set(required_missing))


def resolve_all() -> list[config.ModuleSpec]:
    """Все объявленные модули. Каждый работает независимо и параллельно."""
    return config.module_specs()


def orphans() -> list[str]:
    """Папки в modules/, которых нет в conf.yaml — кандидаты на удаление."""
    declared = {spec.key for spec in config.module_specs()}
    root = config.MODULES_DIR
    if not root.is_dir():
        return []
    result = []
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        if child.name not in declared:
            result.append(child.name)
    return result
