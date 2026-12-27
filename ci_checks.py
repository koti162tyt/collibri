"""
CI Collibri: проверяет ядро и все модули, объявленные в conf.yaml.

Проверки ядра — компиляция и скрипты smoke_*.py из корня.
Каждый модуль клонируется во временную папку, читается его module.yaml,
и в отдельном виртуальном окружении выполняются команды из поля checks.
Если поля checks нет — модуль только компилируется (с предупреждением).

После прогона в репозитории каждого модуля создаётся или обновляется одно
issue с меткой ci и результатами проверок. Токен для issue — CI_ISSUES_TOKEN
(или GITHUB_TOKEN), права Issues: write в репозиториях модулей. Без токена
issues пропускаются, проверки всё равно идут.

Запуск:
    python ci_checks.py
    python ci_checks.py --no-issues
    python ci_checks.py --module ozernik-module
    python ci_checks.py --core-only

Код выхода 0, если всё зелёное, 1 — если упало ядро или любой модуль.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import config  # noqa: E402
from core import modules as core_modules  # noqa: E402

ISSUE_LABEL = "ci"
ISSUE_TITLE = "CI Collibri: {key}"
TAIL_LINES = 30
TAIL_CHARS = 3500
SMOKE_TIMEOUT = 600


# ============================================================
# РЕЗУЛЬТАТЫ
# ============================================================
@dataclass
class CheckResult:
    name: str
    ok: bool
    code: int = 0
    output: str = ""
    skipped: str = ""

    def short(self) -> str:
        if self.skipped:
            return f"пропущено ({self.skipped})"
        return "ok" if self.ok else f"провал (код {self.code})"


@dataclass
class Report:
    key: str
    name: str
    repo: str = ""
    commit: str = ""
    checks: list[CheckResult] = field(default_factory=list)
    error: str = ""
    issue_url: str = ""
    issue_error: str = ""
    issue_state: str = ""

    @property
    def ok(self) -> bool:
        return not self.error and all(c.ok for c in self.checks)


# ============================================================
# ОБЩЕЕ
# ============================================================
def _tail(text: str) -> str:
    """Хвост вывода для отчёта и issue."""
    lines = (text or "").strip().splitlines()
    if len(lines) > TAIL_LINES:
        lines = lines[-TAIL_LINES:]
    result = "\n".join(lines)
    if len(result) > TAIL_CHARS:
        result = "…" + result[-TAIL_CHARS:]
    return result


def _run(
    argv: list[str] | str,
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    timeout: int = 600,
    shell: bool = False,
) -> tuple[int, str]:
    """Запускает команду и возвращает (код, вывод stdout+stderr)."""
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            env=env,
            shell=shell,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or "") + "\n" + (e.stderr or "")
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        return 124, f"таймаут {timeout} с\n{out}"
    except OSError as e:
        return 127, f"не удалось запустить: {type(e).__name__}: {e}"

    output = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode, output


def _base_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["CI"] = "1"
    env["COLLIBRI_CI"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _print_check(prefix: str, result: CheckResult) -> None:
    mark = "ok  " if result.ok else "FAIL"
    extra = "" if result.ok else f" — {result.short()}"
    print(f"[{mark}] {prefix}{result.name}{extra}", flush=True)
    if not result.ok:
        for line in _tail(result.output).splitlines()[-10:]:
            print(f"       {line}", flush=True)


# ============================================================
# ЯДРО
# ============================================================
def _core_files() -> list[Path]:
    files = [ROOT / "main.py"]
    files += sorted((ROOT / "core").glob("*.py"))
    files += sorted(ROOT.glob("smoke_*.py"))
    registry = ROOT / "status_registry.py"
    if registry.exists():
        files.append(registry)
    return [p for p in files if p.exists()]


def check_core() -> list[CheckResult]:
    """Компиляция и smoke-скрипты ядра."""
    results: list[CheckResult] = []

    files = _core_files()
    code, output = _run(
        [sys.executable, "-m", "py_compile", *[str(p) for p in files]],
        cwd=ROOT,
        env=_base_env(),
        timeout=120,
    )
    result = CheckResult("compile", code == 0, code, output)
    _print_check("ядро/", result)
    results.append(result)

    for smoke in sorted(ROOT.glob("smoke_*.py")):
        code, output = _run(
            [sys.executable, str(smoke)],
            cwd=ROOT,
            env=_base_env(),
            timeout=SMOKE_TIMEOUT,
        )
        result = CheckResult(smoke.stem, code == 0, code, output)
        _print_check("ядро/", result)
        results.append(result)

    return results


# ============================================================
# МОДУЛЬ
# ============================================================
def _read_checks(manifest: dict) -> tuple[list[dict], str]:
    """Команды из module.yaml и путь к требованиям для CI.

    Формат:
        checks:
          - name: tests
            run: python -m pytest tests -q
        ci_requirements: requirements-ci.txt

    Допускается и просто строка в checks — тогда она же и имя.
    """
    raw = manifest.get("checks")
    checks: list[dict] = []

    if isinstance(raw, list):
        for index, item in enumerate(raw):
            if isinstance(item, str) and item.strip():
                checks.append({"name": item.strip(), "run": item.strip()})
            elif isinstance(item, dict) and str(item.get("run") or "").strip():
                checks.append({
                    "name": str(item.get("name") or f"check-{index + 1}"),
                    "run": str(item["run"]).strip(),
                })

    requirements = str(manifest.get("ci_requirements") or "").strip()
    return checks, requirements


def _requirements_file(module_dir: Path, manifest: dict) -> tuple[Path | None, str]:
    """Файл зависимостей для CI и текст ошибки, если он указан, но не найден."""
    explicit = str(manifest.get("ci_requirements") or "").strip()
    if explicit:
        path = (module_dir / explicit).resolve()
        if not path.is_file():
            return None, f"ci_requirements указывает на отсутствующий файл {explicit}"
        return path, ""

    default = module_dir / "requirements.txt"
    if default.is_file():
        return default, ""
    return None, ""


def _venv_python(venv: Path) -> Path:
    if os.name == "nt":
        return venv / "Scripts" / "python.exe"
    return venv / "bin" / "python"


def _prepare_module(spec: config.ModuleSpec, workdir: Path, report: Report) -> Path | None:
    """Клонирует (или берёт локальную папку) и возвращает путь к модулю."""
    if spec.path:
        source = (ROOT / spec.path).resolve()
        if not source.is_dir():
            report.error = f"локальная папка модуля не найдена: {spec.path}"
            return None
        return source

    repo = spec.repo or ""
    if not repo:
        report.error = "не указан repo"
        return None

    args = ["git", "clone", "--quiet", "--depth", "1"]
    if spec.ref:
        args += ["--branch", spec.ref]

    dest = workdir / "src" / spec.key
    args += [repo, str(dest)]

    code, output = _run(args, cwd=workdir, env=_base_env(), timeout=600)
    _print_check(f"{spec.key}/", CheckResult("git clone", code == 0, code, output))
    if code != 0:
        report.error = "не удалось клонировать репозиторий: " + _tail(output)
        return None

    code, output = _run(["git", "rev-parse", "HEAD"], cwd=dest, env=_base_env(), timeout=30)
    if code == 0:
        report.commit = output.strip().splitlines()[-1] if output.strip() else ""

    return dest


def _install(module_dir: Path, venv: Path, requirements: Path | None, report: Report) -> CheckResult:
    """Создаёт venv и ставит зависимости. Возвращает результат установки."""
    code, output = _run(
        [sys.executable, "-m", "venv", str(venv)],
        cwd=module_dir,
        env=_base_env(),
        timeout=300,
    )
    if code != 0:
        return CheckResult("venv", False, code, output)

    if requirements is None:
        return CheckResult("install", True, 0, "")

    if not requirements.read_text(encoding="utf-8", errors="replace").strip().replace("#", "").strip():
        return CheckResult("install", True, 0, "")

    python = _venv_python(venv)
    code, output = _run(
        [str(python), "-m", "pip", "install", "--disable-pip-version-check", "-q",
         "-r", str(requirements)],
        cwd=module_dir,
        env=_base_env(),
        timeout=900,
    )
    return CheckResult("install", code == 0, code, output)


def _check_commands(commands: list[dict], module_dir: Path, venv: Path,
                    prefix: str = "") -> list[CheckResult]:
    results: list[CheckResult] = []
    python_bin = venv / ("Scripts" if os.name == "nt" else "bin")
    env = _base_env()
    env["PATH"] = str(python_bin) + os.pathsep + env.get("PATH", "")

    for command in commands:
        name = command["name"]
        code, output = _run(
            command["run"],
            cwd=module_dir,
            env=env,
            timeout=1800,
            shell=True,
        )
        result = CheckResult(name, code == 0, code, output)
        _print_check(prefix, result)
        results.append(result)
    return results


def check_module(spec: config.ModuleSpec, workdir: Path) -> Report:
    name = spec.name or spec.key
    report = Report(key=spec.key, name=name, repo=spec.repo or "")

    module_dir = _prepare_module(spec, workdir, report)
    if module_dir is None:
        return report

    try:
        manifest = core_modules.read_manifest(module_dir)
    except Exception as e:  # noqa: BLE001
        report.error = f"не удалось прочитать module.yaml: {e}"
        return report

    checks, _ = _read_checks(manifest)
    requirements, req_error = _requirements_file(module_dir, manifest)
    if req_error:
        report.error = req_error
        return report

    venv = workdir / "venvs" / spec.key
    install = _install(module_dir, venv, requirements, report)
    _print_check(spec.key + "/", install)
    if not install.ok:
        report.error = "не удалось поставить зависимости: " + _tail(install.output)
        return report

    if not checks:
        # Контракта нет — хотя бы синтаксис.
        checks = [{"name": "compile", "run": "python -m compileall -q ."}]
        report.checks = _check_commands(checks, module_dir, venv, prefix=spec.key + "/")
        if report.ok:
            report.checks.append(CheckResult(
                "module.yaml", True, 0,
                skipped="нет поля checks — проверялась только компиляция",
            ))
        return report

    report.checks = _check_commands(checks, module_dir, venv, prefix=spec.key + "/")
    return report


# ============================================================
# ISSUES
# ============================================================
def _github_slug(url: str) -> tuple[str, str] | None:
    """owner/repo из ссылки GitHub; для других хостов — None."""
    text = (url or "").strip()
    patterns = (
        r"^https?://github\.com/([^/]+)/([^/]+?)(?:\.git)?/?$",
        r"^git@github\.com:([^/]+)/([^/]+?)(?:\.git)?/?$",
        r"^ssh://git@github\.com/([^/]+)/([^/]+?)(?:\.git)?/?$",
    )
    for pattern in patterns:
        match = re.match(pattern, text)
        if match:
            return match.group(1), match.group(2)
    return None


def _issue_body(report: Report, run_url: str) -> str:
    checked = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    status = "✅ все проверки прошли" if report.ok else "❌ есть провалы"
    lines = [
        f"## CI Collibri: {report.name} (`{report.key}`)",
        "",
        f"**Статус:** {status}",
        f"**Время:** {checked}",
    ]
    if report.commit:
        lines.append(f"**Коммит:** `{report.commit}`")
    if report.repo:
        lines.append(f"**Репозиторий:** {report.repo}")
    if run_url:
        lines.append(f"**Прогон:** {run_url}")
    lines.append("")

    if report.error:
        lines += ["### Ошибка запуска", "", "```", _tail(report.error), "```", ""]

    if report.checks:
        lines += ["### Проверки", "", "| Проверка | Результат |", "|---|---|"]
        for check in report.checks:
            name = check.name.replace("|", "\\|")
            if check.skipped:
                status_text = f"пропущено: {check.skipped}"
            elif check.ok:
                status_text = "✅ ok"
            else:
                status_text = f"❌ провал (код {check.code})"
            lines.append(f"| `{name}` | {status_text} |")
        lines.append("")

    for check in report.checks:
        if check.ok:
            continue
        lines += [
            f"<details><summary>Лог: {check.name}</summary>",
            "",
            "```text",
            _tail(check.output),
            "```",
            "",
            "</details>",
            "",
        ]

    lines += [
        "---",
        "_issue обновляется автоматически на каждом прогоне CI из ядра Collibri._",
    ]
    return "\n".join(lines)


def _api(method: str, path: str, token: str, payload: dict | None = None) -> tuple[int, dict]:
    url = "https://api.github.com" + path
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "collibri-ci",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = response.read().decode("utf-8", "replace")
            return response.status, (json.loads(body) if body else {})
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(body)
        except ValueError:
            return e.code, {"message": body[:300]}
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return 0, {"message": f"{type(e).__name__}: {e}"}


def _run_url() -> str:
    server = os.getenv("GITHUB_SERVER_URL")
    repo = os.getenv("GITHUB_REPOSITORY")
    run_id = os.getenv("GITHUB_RUN_ID")
    if server and repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return ""


def _ensure_label(owner: str, repo: str, token: str) -> str:
    """Создаёт метку ci, если её нет. Возвращает текст ошибки или пустую строку."""
    status, answer = _api(
        "POST",
        f"/repos/{owner}/{repo}/labels",
        token,
        {"name": ISSUE_LABEL, "color": "1f883d", "description": "Проверки CI Collibri"},
    )
    # 201 — создана; 422 — уже есть (или нет прав на метки — тогда создание
    # issue ниже всё равно покажет настоящую причину).
    if status in (201, 422):
        return ""
    return f"не удалось создать метку {ISSUE_LABEL}: {status} {answer.get('message')}"


def update_issue(report: Report, token: str, run_url: str) -> None:
    """Заводит issue при провале и закрывает его, когда модуль снова зелёный.

    Красный прогон: одно живое issue с меткой ci (создаётся или открывается
    заново). Зелёный прогон: существующее issue обновляется и закрывается;
    если issue ещё не было — ничего не создаётся.
    """
    slug = _github_slug(report.repo)
    if slug is None:
        report.issue_error = "ссылка не на github.com — issue пропущено"
        return

    owner, repo = slug
    title = ISSUE_TITLE.format(key=report.key)
    body = _issue_body(report, run_url)
    wanted_state = "open" if not report.ok else "closed"

    label_error = _ensure_label(owner, repo, token)

    status, issues = _api(
        "GET",
        f"/repos/{owner}/{repo}/issues?state=all&labels={ISSUE_LABEL}&per_page=100",
        token,
    )
    if status != 200:
        report.issue_error = f"не удалось получить issues: {status} {issues.get('message')}"
        return

    existing = None
    if isinstance(issues, list):
        for issue in issues:
            if isinstance(issue, dict) and issue.get("title") == title:
                existing = issue
                break

    if existing is not None:
        number = existing.get("number")
        payload = {"body": body, "state": wanted_state}
        status, answer = _api(
            "PATCH", f"/repos/{owner}/{repo}/issues/{number}", token, payload
        )
        if status == 200:
            report.issue_url = answer.get("html_url") or existing.get("html_url") or ""
            report.issue_state = wanted_state
        else:
            report.issue_error = f"не удалось обновить issue: {status} {answer.get('message')}"
        return

    if report.ok:
        # Зелёный прогон без прошлых провалов — issue не заводим.
        return

    status, answer = _api(
        "POST",
        f"/repos/{owner}/{repo}/issues",
        token,
        {"title": title, "body": body, "labels": [ISSUE_LABEL]},
    )
    if status == 201:
        report.issue_url = answer.get("html_url") or ""
        report.issue_state = "open"
    else:
        detail = answer.get("message") or ""
        if label_error:
            detail = f"{detail} ({label_error})" if detail else label_error
        report.issue_error = f"не удалось создать issue: {status} {detail}"


# ============================================================
# ИТОГИ
# ============================================================
def _print_summary(reports: list[Report], core_results: list[CheckResult]) -> None:
    print("\n" + "=" * 60, flush=True)
    print("ИТОГИ", flush=True)
    print("=" * 60, flush=True)

    if core_results:
        failed = [c.name for c in core_results if not c.ok]
        print(
            f"ядро: {'ok' if not failed else 'ПРОВАЛ — ' + ', '.join(failed)}",
            flush=True,
        )

    for report in reports:
        status = "ok" if report.ok else "ПРОВАЛ"
        print(f"{report.key}: {status}", flush=True)
        if report.error:
            print(f"  ошибка: {_tail(report.error)}", flush=True)
        if report.issue_url:
            state = "закрыто" if report.issue_state == "closed" else "открыто"
            print(f"  issue ({state}): {report.issue_url}", flush=True)
        if report.issue_error:
            print(f"  issue не создано: {report.issue_error}", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CI Collibri: ядро и модули")
    parser.add_argument("--no-issues", action="store_true", help="не трогать GitHub issues")
    parser.add_argument("--core-only", action="store_true", help="проверить только ядро")
    parser.add_argument("--module", action="append", default=[], help="проверить только указанный ключ")
    parser.add_argument("--keep", action="store_true", help="не удалять временные папки")
    args = parser.parse_args(argv)

    print("=== Проверка ядра ===", flush=True)
    core_results = check_core()

    reports: list[Report] = []
    if not args.core_only:
        specs = config.module_specs()
        if args.module:
            wanted = set(args.module)
            specs = [s for s in specs if s.key in wanted]

        print(f"\n=== Проверка модулей: {len(specs)} ===", flush=True)

        workdir = Path(tempfile.mkdtemp(prefix="collibri-ci-"))
        try:
            for spec in specs:
                print(f"\n--- {spec.key} ---", flush=True)
                try:
                    reports.append(check_module(spec, workdir))
                except Exception as e:  # noqa: BLE001
                    report = Report(key=spec.key, name=spec.name or spec.key, repo=spec.repo or "")
                    report.error = f"{type(e).__name__}: {e}"
                    print(f"[FAIL] {spec.key}: {report.error}", flush=True)
                    reports.append(report)
        finally:
            if not args.keep:
                shutil.rmtree(workdir, ignore_errors=True)

        if not args.no_issues:
            token = (os.getenv("CI_ISSUES_TOKEN") or os.getenv("GITHUB_TOKEN") or "").strip()
            if not token:
                print("\nissues пропущены: нет CI_ISSUES_TOKEN или GITHUB_TOKEN", flush=True)
            else:
                run_url = _run_url()
                for report in reports:
                    update_issue(report, token, run_url)

    _print_summary(reports, core_results)

    failed = any(not c.ok for c in core_results) or any(not r.ok for r in reports)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
