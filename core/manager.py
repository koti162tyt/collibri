"""
Менеджер модулей: каждый объявленный модуль работает своим процессом.

Модули запускаются параллельно и не зависят друг от друга: падение одного
не трогает остальные. Переключение «включён/выключен» и рестарт применяются
на ходу — без перезапуска панели и без перезапуска соседних модулей.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from . import config, modules

# Как часто проверять conf.yaml на изменение состава модулей.
RECONCILE_INTERVAL = 5.0

# Как часто спрашивать git, не вышло ли обновление модуля.
UPDATE_INTERVAL = 300.0


class ModuleRuntime:
    """Один запущенный модуль: процесс, супервизор, счётчики."""

    def __init__(self, key: str) -> None:
        self.key = key
        self.name = key
        self.entry: str | None = None
        self.workdir: str | None = None
        self.proc: subprocess.Popen | None = None
        self.thread: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.restarts = 0
        self.started_at: float | None = None
        self.state = "stopped"       # stopped | starting | running | restarting | failed
        self.last_error: str | None = None
        self.exit_code: int | None = None
        # Номер поколения: супервизор пишет состояние, только если оно его.
        self.generation = 0
        # Защита от одновременного старта из реконсилера и из панели.
        self.op_lock = threading.RLock()
        # Модуль завершился штатно или исчерпал рестарты — сам не поднимаем.
        self.auto_start_blocked = False
        # Последний отчёт об установке зависимостей: installed | cached | none | ошибка.
        self.deps: str | None = None
        # Переменные из манифеста, которых нет в окружении раннера.
        self.missing_env: list[str] = []
        # Что модуль объявил в module.yaml — для панели.
        self.env_declared: list[dict] = []
        # Обновления из git: локальная ревизия, удалённая и признак новизны.
        self.local_revision: str | None = None
        self.remote_revision: str | None = None
        self.update_available = False
        # Веб-интерфейс модуля: слушает локальный порт, панель проксирует.
        self.web = False
        self.web_path = ""
        # public: true — прокси без админского токена, для внешних клиентов.
        self.public = False
        # Зависимости от соседних модулей: обязательные и рекомендуемые.
        self.requires: list[str] = []
        self.recommends: list[str] = []
        self.missing_requires: list[str] = []
        self.missing_recommends: list[str] = []
        # Клонирование: если оно ещё ни разу не удалось, надо повторять с
        # нарастающей паузой. На free Render первый clone может упасть из-за
        # сети, и модуль обязан подняться сам, когда сеть вернётся.
        self.synced_ok = False
        self.sync_attempts = 0
        self.next_sync_at = 0.0

    def pid(self) -> int | None:
        proc = self.proc
        return proc.pid if proc is not None and proc.poll() is None else None

    def uptime(self) -> float:
        if self.state != "running" or self.started_at is None:
            return 0.0
        return time.monotonic() - self.started_at

    def snapshot(self) -> dict:
        return {
            "key": self.key,
            "name": self.name,
            "entry": Path(self.entry).name if self.entry else None,
            "workdir": self.workdir,
            "state": self.state,
            "pid": self.pid(),
            "uptime": round(self.uptime(), 1),
            "restarts": self.restarts,
            "last_error": self.last_error,
            "exit_code": self.exit_code,
            "deps": self.deps,
            "missing_env": list(self.missing_env),
            "env_declared": list(self.env_declared),
            "local_revision": self.local_revision,
            "remote_revision": self.remote_revision,
            "update_available": self.update_available,
            "web": self.web,
            "web_path": self.web_path,
            "public": self.public,
            "requires": list(self.requires),
            "recommends": list(self.recommends),
            "missing_requires": list(self.missing_requires),
            "missing_recommends": list(self.missing_recommends),
        }


def _module_command(entry: str, env: dict) -> list[str]:
    """Команда запуска модуля.

    Если у модуля есть свои зависимости, стартуем через загрузчик из
    core.isolate: он ставит каталог deps первым в sys.path и убирает из
    поиска чужие копии тех же пакетов. Без этого системный flask и
    модульный werkzeug смешивались и модуль падал на импорте.
    """
    if env.get("PANEL_DEPS_DIR"):
        loader = str(config.ROOT / "core" / "isolate.py")
        return [sys.executable, "-u", loader, entry]
    return [sys.executable, "-u", entry]


class ModuleManager:
    """Держит по супервизору на каждый включённый модуль."""

    def __init__(
        self,
        stop_event: threading.Event,
        supervisor: dict,
        on_log: Callable[[str, str], None] | None = None,
        index_of: Callable[[str], int] | None = None,
    ) -> None:
        self._stop = stop_event
        self._delay = supervisor["delay"]
        self._max_restarts = supervisor["max_restarts"]
        self._reset_after = supervisor["reset_after"]
        self._on_log = on_log
        self._index_of = index_of

        self._lock = threading.Lock()
        self._runtimes: dict[str, ModuleRuntime] = {}
        self._reconciler: threading.Thread | None = None
        self._updater: threading.Thread | None = None
        self._auto_update = False
        # Блокировки по ключу модуля: панель и реконсилер не должны
        # одновременно клонировать и запускать один и тот же модуль.
        self._key_locks: dict[str, threading.RLock] = {}
        self._key_locks_guard = threading.Lock()

    def _key_lock(self, key: str) -> threading.RLock:
        with self._key_locks_guard:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._key_locks[key] = lock
            return lock

    # --------------------------------------------------------
    # чтение состояния
    # --------------------------------------------------------
    def snapshot(self) -> dict[str, dict]:
        with self._lock:
            return {key: rt.snapshot() for key, rt in self._runtimes.items()}

    def running_keys(self) -> list[str]:
        with self._lock:
            return [key for key, rt in self._runtimes.items() if rt.state == "running"]

    def get(self, key: str) -> ModuleRuntime | None:
        with self._lock:
            return self._runtimes.get(key)

    # --------------------------------------------------------
    # управление
    # --------------------------------------------------------
    def _log(self, key: str, stream: str, line: str) -> None:
        if self._on_log is not None:
            try:
                self._on_log(key, stream, line)
            except Exception:
                pass

    def start_module(self, spec: config.ModuleSpec, do_sync: bool = True) -> dict:
        """Синхронизирует, ставит зависимости и запускает модуль.

        Весь путь выполняется под блокировкой ключа: панель и реконсилер
        не должны одновременно клонировать один модуль — иначе второй
        видит недоклонированную папку и падает с «папка не найдена».
        """
        with self._key_lock(spec.key):
            return self._start_locked(spec, do_sync=do_sync)

    def _start_locked(self, spec: config.ModuleSpec, do_sync: bool) -> dict:
        sync_report: dict = {"key": spec.key, "action": None, "error": None, "deps": None}

        with self._lock:
            rt = self._runtimes.setdefault(spec.key, ModuleRuntime(spec.key))

        # Если предыдущий clone упал, повторяем его, даже когда панель или
        # реконсилер просят старт без синхронизации: иначе модуль навсегда
        # останется «папка не найдена».
        if do_sync or not rt.synced_ok:
            try:
                sync_report = modules.sync(spec)
            except modules.ModuleError as e:
                sync_report = {"key": spec.key, "error": str(e), "action": None, "deps": None}

            if sync_report.get("error"):
                with self._lock:
                    rt.sync_attempts += 1
                    backoff = min(300.0, 5.0 * (2 ** min(rt.sync_attempts - 1, 6)))
                    rt.next_sync_at = time.monotonic() + backoff
                    rt.state = "failed"
                    rt.last_error = sync_report["error"]
                return sync_report

            with self._lock:
                rt.synced_ok = True
                rt.sync_attempts = 0
                rt.next_sync_at = 0.0

        # Модуль уже склонирован — дальше только зависимости и запуск.
        if sync_report.get("action") is None:
            sync_report["action"] = "cached"

        # Зависимости ставим после клона: на free Render диск пустой при каждом
        # старте, поэтому без этого шага модуль упадёт на первом import.
        try:
            deps_report = modules.install_deps(spec)
        except modules.ModuleError as e:
            deps_report = {"key": spec.key, "error": str(e), "action": None}
        sync_report["deps"] = deps_report

        if deps_report.get("error"):
            with self._lock:
                rt = self._runtimes.setdefault(spec.key, ModuleRuntime(spec.key))
                rt.state = "failed"
                rt.last_error = str(deps_report["error"])
            sync_report["error"] = deps_report["error"]
            return sync_report

        with self._lock:
            rt = self._runtimes.setdefault(spec.key, ModuleRuntime(spec.key))
            rt.deps = deps_report.get("action") or "none"

        try:
            launch = modules.launch_spec(spec)
        except modules.ModuleError as e:
            with self._lock:
                rt = self._runtimes.setdefault(spec.key, ModuleRuntime(spec.key))
                rt.state = "failed"
                rt.last_error = str(e)
            sync_report["error"] = str(e)
            return sync_report

        with self._lock:
            rt = self._runtimes.get(spec.key) or ModuleRuntime(spec.key)
            self._runtimes[spec.key] = rt

        # Незаданные переменные окружения — частая причина «модуль не
        # запускается»: модуль объявил ${TOKEN}, а в окружении его нет.
        missing_env = launch.get("missing_env") or []
        declared = []
        try:
            manifest = modules.read_manifest(modules.module_dir(spec))
            declared = modules.requirements_report(manifest)["declared"]
        except modules.ModuleError:
            declared = []

        with self._lock:
            rt.missing_env = missing_env
            rt.env_declared = declared
            rt.web = bool(launch.get("web"))
            rt.web_path = launch.get("web_path") or ""
            rt.public = bool(launch.get("public"))
            rt.requires = list(launch.get("requires") or [])
            rt.recommends = list(launch.get("recommends") or [])

        if missing_env:
            print(
                f"[modules] {spec.key}: не заданы переменные окружения: "
                + ", ".join(missing_env),
                flush=True,
            )

        # Зависимости от соседних модулей: без обязательных соседей модуль
        # не запускаем, он ждёт их появления. Рекомендуемые только
        # отмечаем — модуль работает и без них.
        with self._lock:
            running = {k for k, r in self._runtimes.items() if r.state == "running"}
        missing_requires = [
            key for key in rt.requires if key != spec.key and key not in running
        ]
        missing_recommends = [
            key for key in rt.recommends if key != spec.key and key not in running
        ]

        with self._lock:
            rt.missing_requires = missing_requires
            rt.missing_recommends = missing_recommends

        if missing_requires:
            with self._lock:
                rt.state = "waiting"
                rt.last_error = (
                    "ждёт соседние модули: " + ", ".join(missing_requires)
                )
            print(
                f"[modules] {spec.key}: ждёт соседей — {', '.join(missing_requires)}",
                flush=True,
            )
            return {**sync_report, "waiting": True, "missing_requires": missing_requires}

        if missing_recommends:
            print(
                f"[modules] {spec.key}: не запущены рекомендуемые соседи: "
                + ", ".join(missing_recommends),
                flush=True,
            )

        # Один старт на модуль: реконсилер и панель не должны поднять два процесса.
        with rt.op_lock:
            with self._lock:
                if rt.proc is not None and rt.proc.poll() is None:
                    return {**sync_report, "already_running": True}

                rt.generation += 1
                generation = rt.generation
                rt.name = launch["name"]
                rt.entry = launch["entry"]
                rt.workdir = launch["workdir"]
                rt.restarts = 0
                rt.state = "starting"
                rt.last_error = None
                rt.exit_code = None
                rt.auto_start_blocked = False
                rt.stop_event = threading.Event()

                thread = threading.Thread(
                    target=self._supervise,
                    args=(rt, dict(launch), generation),
                    daemon=True,
                    name=f"module-{spec.key}",
                )
                rt.thread = thread
                thread.start()

        return {**sync_report, "already_running": False}

    def stop_module(self, key: str, timeout: float = 10.0) -> bool:
        """Гасит модуль. Панель и остальные модули продолжают работу."""
        with self._key_lock(key):
            return self._stop_locked(key, timeout=timeout)

    def _stop_locked(self, key: str, timeout: float) -> bool:
        with self._lock:
            rt = self._runtimes.get(key)
            if rt is None:
                return False
            rt.stop_event.set()
            rt.generation += 1        # старый супервизор больше не хозяин
            rt.auto_start_blocked = True
            proc = rt.proc
            rt.state = "stopped"

        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass

        with self._lock:
            rt = self._runtimes.get(key)
            if rt is not None:
                rt.proc = None
                rt.started_at = None
                rt.state = "stopped"
        print(f"[modules] {key} остановлен", flush=True)
        return True

    def restart_module(self, key: str) -> bool:
        """Горячий перезапуск одного модуля, без панели и без соседей.

        Синхронизация отключена: рестарт не должен откатывать локальные правки
        и не должен упираться в git, когда модуль правили вручную.
        """
        rt = self.get(key)
        if rt is None:
            return False
        spec = self._spec_for(key)
        if spec is None:
            return False
        with self._key_lock(key):
            self._stop_locked(key, timeout=10.0)
            self._start_locked(spec, do_sync=False)
        print(f"[modules] {key} перезапущен", flush=True)
        return True

    def stop_all(self, timeout: float = 5.0) -> None:
        with self._lock:
            keys = list(self._runtimes)
        for key in keys:
            self.stop_module(key, timeout=timeout)

    def _spec_for(self, key: str) -> config.ModuleSpec | None:
        try:
            for spec in config.module_specs():
                if spec.key == key:
                    return spec
        except config.ConfigError:
            return None
        return None

    # --------------------------------------------------------
    # автоматическое применение изменений conf.yaml
    # --------------------------------------------------------
    def reconcile(self) -> dict:
        """Приводит набор процессов в соответствие с conf.yaml.

        Вызывается периодически и после явных действий из панели: включённый
        модуль поднимается, выключенный гасится, остальные не затрагиваются.
        """
        try:
            specs = config.module_specs()
        except config.ConfigError as e:
            print(f"[modules] conf.yaml: {e}", flush=True)
            return {"error": str(e), "started": [], "stopped": []}

        wanted = {spec.key: spec for spec in specs if spec.enabled}

        with self._lock:
            known = set(self._runtimes)

        started, stopped = [], []
        for key in list(wanted):
            rt = self.get(key)
            if rt is None:
                self.start_module(wanted[key])
                started.append(key)
                continue

            if not rt.synced_ok:
                # Клон ещё не удавался: пробуем снова, но не чаще паузы,
                # иначе недоступный git займёт все циклы реконсиляции.
                if time.monotonic() < rt.next_sync_at:
                    continue
                self.start_module(wanted[key])
                started.append(key)
                continue

            if rt.state == "waiting":
                # Ждёт соседей: пробуем, только если они могли подняться.
                with self._lock:
                    running = {
                        k for k, r in self._runtimes.items() if r.state == "running"
                    }
                still_missing = [
                    dep for dep in rt.requires
                    if dep != key and dep not in running
                ]
                if still_missing:
                    with self._lock:
                        rt.missing_requires = still_missing
                        rt.last_error = (
                            "ждёт соседние модули: " + ", ".join(still_missing)
                        )
                    continue
                self.start_module(wanted[key], do_sync=False)
                started.append(key)
                continue

            if rt.state in ("failed", "stopped") and rt.auto_start_blocked:
                # Модуль упал или завершился сам: автоматически не воскрешаем,
                # иначе падение в цикле будет держать панель в вечном рестарте.
                continue
            if rt.state in ("running", "starting", "restarting"):
                continue
            self.start_module(wanted[key], do_sync=False)
            started.append(key)

        for key in known - set(wanted):
            self.stop_module(key)
            stopped.append(key)

        # Сосед остановился — зависимые от него тоже должны остановиться,
        # чтобы не остаться с битыми вызовами. Их остановим и переведём
        # в ожидание: реконсилер поднимет, когда сосед вернётся.
        cascaded = self._stop_dependents(set(wanted))
        stopped.extend(cascaded)

        self._refresh_missing_deps()

        return {
            "started": started,
            "stopped": stopped,
            "error": None,
            "waiting": [
                k for k, r in self.snapshot().items() if r.get("state") == "waiting"
            ],
        }

    def _refresh_missing_deps(self) -> None:
        """Пересчитывает отсутствующих соседей у всех модулей.

        Иначе поля остались бы с момента запуска: сосед мог появиться или
        пропасть уже после того, как модуль стартовал.
        """
        with self._lock:
            running = {
                k for k, r in self._runtimes.items() if r.state == "running"
            }
            items = list(self._runtimes.items())

        for key, rt in items:
            missing_req = [dep for dep in rt.requires if dep != key and dep not in running]
            missing_rec = [dep for dep in rt.recommends if dep != key and dep not in running]
            with self._lock:
                rt.missing_requires = missing_req
                rt.missing_recommends = missing_rec

    def _stop_dependents(self, wanted: set[str]) -> list[str]:
        """Останавливает модули, у которых обязательный сосед не работает.

        Возвращает ключи остановленных. Модуль встаёт в состояние waiting —
        реконсилер поднимет его обратно, когда сосед вернётся.
        """
        with self._lock:
            runtime_items = list(self._runtimes.items())

        # Кого трогать: только работающие модули с зависимостями.
        for key, rt in runtime_items:
            if rt.state not in ("running", "starting", "restarting"):
                continue
            if not rt.requires:
                continue

            with self._lock:
                running = {
                    k for k, r in self._runtimes.items()
                    if r.state == "running" and k != key
                }

            missing = [
                dep for dep in rt.requires
                if dep != key and dep not in running
            ]
            if not missing:
                continue

            print(
                f"[modules] {key}: сосед недоступен ({', '.join(missing)}) — "
                "останавливаю и жду",
                flush=True,
            )
            self.stop_module(key)
            with self._lock:
                rt = self._runtimes.get(key)
                if rt is not None:
                    # Не блокируем автозапуск: это не падение модуля,
                    # а ожидание соседа. Реконсилер поднимет его сам.
                    rt.auto_start_blocked = False
                    rt.state = "waiting"
                    rt.missing_requires = missing
                    rt.last_error = (
                        "ждёт соседние модули: " + ", ".join(missing)
                    )

        return [
            k for k, r in self.snapshot().items()
            if r.get("state") == "waiting"
        ]

    # --------------------------------------------------------
    # обновления из git
    # --------------------------------------------------------
    def check_update(self, key: str) -> dict:
        """Есть ли в репозитории модуля новый коммит.

        Ничего не меняет: только спрашивает удалённую ревизию через
        ls-remote и сравнивает с локальной. Безопасно вызывать часто.
        """
        spec = self._spec_for(key)
        if spec is None:
            return {"key": key, "error": "модуль не объявлен"}

        local = modules.local_revision(spec)
        remote, error = modules.remote_revision(spec)

        return {
            "key": key,
            "local": local,
            "remote": remote,
            "available": bool(remote and local and remote != local),
            "error": error,
        }

    def check_updates(self) -> list[dict]:
        """Проверяет все объявленные модули. Ничего не запускает."""
        try:
            specs = config.module_specs()
        except config.ConfigError as e:
            return [{"key": None, "error": str(e)}]

        results = []
        for spec in specs:
            if not spec.is_git:
                continue
            report = self.check_update(spec.key)
            with self._lock:
                rt = self._runtimes.get(spec.key)
                if rt is not None:
                    rt.update_available = bool(report.get("available"))
                    rt.remote_revision = report.get("remote")
                    rt.local_revision = report.get("local")
            results.append(report)
        return results

    def update_module(self, key: str) -> dict:
        """Подтягивает обновление и перезапускает модуль, если оно было.

        Возвращает отчёт: changed=False, если коммит не изменился — тогда
        работающий процесс не трогаем.
        """
        spec = self._spec_for(key)
        if spec is None:
            return {"key": key, "error": "модуль не объявлен"}

        with self._key_lock(key):
            try:
                report = modules.sync(spec)
            except modules.ModuleError as e:
                return {"key": key, "error": str(e), "changed": False}

            if report.get("error"):
                with self._lock:
                    rt = self._runtimes.get(key)
                    if rt is not None:
                        rt.last_error = report["error"]
                return report

            with self._lock:
                rt = self._runtimes.get(key)
                if rt is not None:
                    rt.local_revision = report.get("revision")
                    rt.update_available = False

            if not report.get("changed"):
                print(f"[modules] {key}: обновлений нет", flush=True)
                return report

            print(
                f"[modules] {key}: обновлён "
                f"{(report.get('previous') or '—')[:7]} → {(report.get('revision') or '—')[:7]}",
                flush=True,
            )

            running = False
            with self._lock:
                rt = self._runtimes.get(key)
                running = rt is not None and rt.state in ("running", "starting", "restarting")

            if running:
                self._stop_locked(key, timeout=10.0)
                self._start_locked(spec, do_sync=False)

        return report

    def start_reconciler(self) -> None:
        """Фоновый цикл: правка conf.yaml применяется без рестарта панели."""
        if self._reconciler is not None:
            return

        def loop() -> None:
            self.reconcile()
            while not self._stop.wait(RECONCILE_INTERVAL):
                self.reconcile()

        self._reconciler = threading.Thread(target=loop, daemon=True, name="module-reconciler")
        self._reconciler.start()

    # --------------------------------------------------------
    # автообновление модулей
    # --------------------------------------------------------
    def start_updater(self, interval: float = UPDATE_INTERVAL, auto_apply: bool = False) -> None:
        """Фоновый цикл проверки обновлений в git.

        auto_apply=True — найденное обновление сразу подтягивается и модуль
        перезапускается. Иначе только поднимается флаг для панели, и решение
        принимает человек кнопкой.
        """
        if self._updater is not None:
            return

        self._auto_update = auto_apply

        def loop() -> None:
            # Первую проверку откладываем: при старте идёт клонирование.
            if self._stop.wait(min(30.0, interval)):
                return
            while True:
                try:
                    self.check_updates()
                    if self._auto_update:
                        self.apply_updates()
                except Exception as e:
                    print(f"[modules] автообновление: {e}", flush=True)
                if self._stop.wait(interval):
                    return

        self._updater = threading.Thread(target=loop, daemon=True, name="module-updater")
        self._updater.start()

    def apply_updates(self) -> list[dict]:
        """Подтягивает все доступные обновления. Возвращает отчёты."""
        reports = []
        try:
            specs = config.module_specs()
        except config.ConfigError:
            return reports

        for spec in specs:
            if not spec.is_git or not spec.sync:
                continue
            try:
                report = self.update_module(spec.key)
            except Exception as e:
                report = {"key": spec.key, "error": str(e), "changed": False}
            if report.get("changed") or report.get("error"):
                reports.append(report)
        return reports

    # --------------------------------------------------------
    # супервизор одного модуля
    # --------------------------------------------------------
    def _supervise(self, rt: ModuleRuntime, launch: dict, generation: int) -> None:
        entry = launch["entry"]
        workdir = launch["workdir"]
        display = launch["name"]
        restarts = 0
        started_at: float | None = None

        def alive() -> bool:
            """Нас не остановили и поколение не сменилось."""
            return (
                not rt.stop_event.is_set()
                and not self._stop.is_set()
                and rt.generation == generation
            )

        while alive():
            env = dict(os.environ)
            env.update(launch.get("env") or {})
            try:
                proc = subprocess.Popen(
                    _module_command(entry, env),
                    cwd=workdir,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    env=env,
                )
            except OSError as e:
                with self._lock:
                    rt.state = "failed"
                    rt.last_error = f"не удалось запустить: {e}"
                    rt.auto_start_blocked = True
                print(f"[modules] {rt.key}: {e}", flush=True)
                return

            with self._lock:
                rt.proc = proc
                rt.started_at = time.monotonic()
                rt.state = "running"
                rt.exit_code = None
            started_at = time.monotonic()
            print(f"[modules] {display} запущен (PID {proc.pid}) из {workdir}", flush=True)

            try:
                for line in iter(proc.stdout.readline, ""):
                    line = line.rstrip("\n")
                    print(f"[{display}] {line}", flush=True)
                    self._log(rt.key, "stdout", line)
            except Exception as e:
                print(f"[modules] {rt.key}: ошибка чтения stdout: {e}", flush=True)

            proc.wait()
            with self._lock:
                rt.proc = None
                rt.started_at = None

            if not alive():
                return

            code = proc.returncode
            uptime = time.monotonic() - (started_at or time.monotonic())
            with self._lock:
                rt.exit_code = code

            if code == 0:
                # Модуль завершился сам: не воскрешаем, но и не считаем ошибкой.
                with self._lock:
                    rt.state = "stopped"
                    rt.last_error = None
                    rt.auto_start_blocked = True
                print(f"[modules] {display} завершился штатно", flush=True)
                return

            if uptime >= self._reset_after and restarts > 0:
                print(f"[modules] {display}: uptime {uptime:.0f}s — счётчик сброшен", flush=True)
                restarts = 0

            if restarts >= self._max_restarts:
                with self._lock:
                    rt.state = "failed"
                    rt.last_error = f"лимит рестартов ({self._max_restarts}), код {code}"
                    rt.auto_start_blocked = True
                print(f"[modules] {display}: лимит рестартов ({self._max_restarts})", flush=True)
                return

            restarts += 1
            with self._lock:
                rt.state = "restarting"
                rt.restarts += 1
                rt.last_error = f"упал (код {code}), рестарт {restarts}/{self._max_restarts}"
            print(f"[modules] {display} упал (код {code}), "
                  f"рестарт {restarts}/{self._max_restarts}", flush=True)

            if rt.stop_event.wait(timeout=self._delay):
                return
