"""Проверка префиксного захвата env: tg_bot_* даёт модулю все переменные с префиксом."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TMP = Path(tempfile.mkdtemp(prefix="tgprefix-"))
CONF = TMP / "conf.yaml"
MODULES = TMP / "modules"

os.environ["BOT_CONF_FILE"] = str(CONF)
os.environ["BOT_MODULES_DIR"] = str(MODULES)
os.environ.pop("MODULES_ENABLED", None)

failures = []


def check(name, ok, detail=""):
    print(f"[{'ok  ' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        failures.append(name)


# Модуль печатает все свои tg_bot_* переменные.
repo = TMP / "tg-bot-module"
repo.mkdir()
(repo / "bot.py").write_text(
    "import os\n"
    "vars = {k: v for k, v in os.environ.items() if k.lower().startswith('tg_bot_')}\n"
    "for k in sorted(vars):\n"
    "    print(f'{k}={vars[k]}', flush=True)\n"
    "print('COUNT=' + str(len(vars)), flush=True)\n",
    encoding="utf-8",
)
(repo / "module.yaml").write_text(
    "name: TG bots\n"
    "entry: bot.py\n"
    "env:\n"
    "  tg_bot_*:\n"
    "    required: true\n"
    "    description: 'токены всех телеграм-ботов'\n",
    encoding="utf-8",
)
for args in (["init", "-q", "-b", "main"], ["add", "."],
             ["-c", "user.email=t@e.st", "-c", "user.name=T", "commit", "-q", "-m", "i"]):
    subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)

CONF.write_text(f"modules:\n  - repo: {repo.as_uri()}\n", encoding="utf-8")

sys.path.insert(0, str(ROOT))
from core import config, modules

for name in ("TG_BOT_TOKEN", "TG_BOT_OWNER", "TG_BOT_TOKEN_2"):
    os.environ.pop(name, None)

try:
    spec = config.module_specs()[0]
    modules.sync(spec)
    manifest = modules.read_manifest(modules.module_dir(spec))

    # --- без переменных: обязательное требование не выполнено ---
    report = modules.requirements_report(manifest, {})
    check("без tg_bot_* требование не выполнено",
          report["required_missing"] == ["tg_bot_*"], str(report["required_missing"]))

    manifest["env"]["tg_bot_*"]["required"] = True
    try:
        modules.launch_spec(spec)
        check("без tg_bot_* модуль не стартует", False)
    except modules.ModuleError as e:
        check("без tg_bot_* модуль не стартует", "tg_bot_*" in str(e), str(e))

    # --- с переменными: все они доходят до процесса ---
    os.environ["TG_BOT_TOKEN"] = "111:AAA"
    os.environ["TG_BOT_OWNER"] = "42"
    os.environ["TG_BOT_TOKEN_2"] = "222:BBB"

    report = modules.requirements_report(manifest)
    check("с tg_bot_* требование выполнено", report["required_missing"] == [],
          str(report["required_missing"]))
    check("найдено хотя бы одно", "tg_bot_*" in report["found"], str(report["found"]))

    launch = modules.launch_spec(spec)
    check("все три переменные попали в env",
          all(launch["env"].get(k) == v for k, v in
              {"TG_BOT_TOKEN": "111:AAA", "TG_BOT_OWNER": "42", "TG_BOT_TOKEN_2": "222:BBB"}.items()),
          str({k: v for k, v in launch["env"].items() if "TG_BOT" in k}))

    # --- запуск: модуль реально видит все три ---
    env = dict(os.environ)
    env.update(launch["env"])
    proc = subprocess.run([sys.executable, launch["entry"]], cwd=launch["workdir"],
                          env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=30)
    out = proc.stdout
    check("модуль видит TG_BOT_TOKEN", "TG_BOT_TOKEN=111:AAA" in out, out[:200])
    check("модуль видит TG_BOT_OWNER", "TG_BOT_OWNER=42" in out, out[:200])
    check("модуль видит TG_BOT_TOKEN_2", "TG_BOT_TOKEN_2=222:BBB" in out, out[:200])
    check("лишних tg_bot_ нет", "COUNT=3" in out, out[:200])

    # --- регистр: на Windows имена в верхнем, шаблон в нижнем ---
    check("префикс в нижнем срабатывает на верхние имена",
          launch["env"].get("TG_BOT_TOKEN") == "111:AAA", "")

finally:
    for name in ("TG_BOT_TOKEN", "TG_BOT_OWNER", "TG_BOT_TOKEN_2"):
        os.environ.pop(name, None)
    shutil.rmtree(TMP, ignore_errors=True)

print()
if failures:
    print(f"ПРОВАЛЕНО: {len(failures)} — {', '.join(failures)}")
    sys.exit(1)
print("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ")
