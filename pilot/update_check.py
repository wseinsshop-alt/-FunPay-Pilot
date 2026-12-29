"""Pin update approval to one exact revision of the owner's main branch."""

import json
import os
import re
import secrets
import time
from pathlib import Path
from urllib.request import Request, build_opener

from . import __version__
from .errors import InputError
from .telegram import NoRedirect

REPO = "wseinsshop-alt/-FunPay-Pilot"
HEAD = f"https://api.github.com/repos/{REPO}/git/ref/heads/main"
SHA = re.compile(r"[0-9a-f]{40}")
STATUS = {
    "preparing": "Подготовка версии и проверка зависимостей.",
    "activating": "Резервная копия создана. Проверяется новая служба.",
    "ok": "Обновление установлено. Служба подтвердила запуск.",
    "aborted": "Обновление отклонено до переключения. Проверьте main, зависимости и тесты.",
    "rollback": "Запуск не подтверждён. Предыдущая версия и база восстановлены.",
    "failed": "Нужна проверка на VPS. Изучите журнал службы обслуживания.",
    "rejected": "Запрос обслуживания устарел или отклонён.",
}


def version_tuple(value):
    match = re.fullmatch(r"(\d{1,8})\.(\d{1,8})\.(\d{1,8})(?:-dev\.(\d{1,8}))?", value)
    if not match:
        raise ValueError("Неизвестный формат версии.")
    major, minor, patch = (int(match[i]) for i in (1, 2, 3))
    return major, minor, patch, int(match[4] is None), int(match[4] or 0)


def get(url):
    req = Request(url, headers={"User-Agent": "FunPay-Pilot", "Cache-Control": "no-cache"})
    with build_opener(NoRedirect()).open(req, timeout=10) as response:
        data = response.read(8193)
    if len(data) > 8192:
        raise ValueError
    return data.decode("utf-8")


def check():
    try:
        target = json.loads(get(HEAD))
        sha = target["object"]["sha"]
        if (
            target["ref"] != "refs/heads/main"
            or target["object"]["type"] != "commit"
            or not SHA.fullmatch(sha)
        ):
            raise ValueError
        raw = get(f"https://raw.githubusercontent.com/{REPO}/{sha}/pilot/__init__.py")
        versions = re.findall(r"""^__version__\s*=\s*['"]([^'"]+)['"]\s*$""", raw, re.M)
        if len(versions) != 1:
            raise ValueError
        latest = versions[0]
        return {
            "sha": sha,
            "latest": latest,
            "newer": version_tuple(latest) > version_tuple(__version__),
            "checked": int(time.time()),
        }
    except Exception:
        return {"error": "Не удалось проверить версию. Повторите позже.", "checked": int(time.time())}


def directory():
    root = os.getenv("PILOT_MAINTENANCE_DIR")
    if root and (p := Path(root)).is_absolute() and p.is_dir() and not p.is_symlink():
        return p
    return None


def read_status():
    root = directory()
    if not root:
        return None
    try:
        path = root.parent / "status.json"
        if path.is_symlink() or path.stat().st_size > 2048:
            return None
        data = json.loads(path.read_text())
        if data.get("state") in STATUS and re.fullmatch(r"[a-f0-9]{32}", data["id"]):
            return data
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return None


def request(action, target=None):
    root = directory()
    if root is None:
        raise InputError("Служба обслуживания не настроена. Запустите установщик на VPS.")
    now = int(time.time())
    job = {"id": secrets.token_hex(16), "action": action, "created": now}
    if action == "update":
        if (
            not target
            or not target.get("newer")
            or not SHA.fullmatch(target.get("sha", ""))
            or not 0 <= now - target.get("checked", 0) < 900
            or version_tuple(target["latest"]) <= version_tuple(__version__)
        ):
            raise InputError("Повторите проверку версии.")
        job.update(sha=target["sha"], version=target["latest"])
    elif action != "remove":
        raise InputError("Неизвестная операция.")
    path = root / ("." + job["id"])
    try:
        with path.open("x", encoding="ascii") as f:
            os.fchmod(f.fileno(), 0o600)
            json.dump(job, f)
            f.flush()
            os.fsync(f.fileno())
        os.link(path, root / "request.json")
    except FileExistsError:
        raise InputError("Другая операция уже запрошена.") from None
    except OSError:
        raise InputError("Не удалось передать запрос службе.") from None
    finally:
        path.unlink(missing_ok=True)
    return job["id"]
