"""Only fixed file requests cross the boundary between the bot and the system service."""

import fcntl
import json
import os
import secrets
import time
from pathlib import Path

from . import __version__
from .release import SHA, Release, latest_release, version_tuple

BASE = Path("/opt/funpay-pilot")
STATUS = BASE / "update-status"
CURRENT = Path(__file__).resolve().parents[1]
REQUEST_TTL = 300
PROTOCOL = "2"
# Keep the release identity of this process even when /current is switched.
try:
    _commit = (CURRENT / ".commit").read_text(encoding="ascii").strip()
    COMMIT = _commit if SHA.fullmatch(_commit) else ""
except (OSError, UnicodeError):
    COMMIT = ""


def latest_version():
    return latest_release().version


def update_available(version):
    return version_tuple(version) > version_tuple(__version__)


def verify_target(target):
    if not update_available(target.version) or target.commit == COMMIT:
        raise ValueError("Нет подтверждённого нового релиза.")


def result():
    try:
        raw = json.loads(STATUS.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and raw.get("state") in {"running", "ok", "failed", "rollback"}:
            if (
                raw["state"] == "ok"
                and raw.get("action") == "update"
                and (raw.get("commit") != COMMIT or raw.get("version") != __version__)
            ):
                return {
                    **raw,
                    "state": "failed",
                    "message": "Версия работающего процесса не совпадает с отчётом службы.",
                }
            if raw["state"] == "running" and time.time() - int(raw["time"]) > 960:
                return {
                    **raw,
                    "state": "failed",
                    "message": "Служба не сообщила результат вовремя. Проверьте журнал.",
                }
            return raw
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return {}


def status():
    return str(result().get("message") or "Нет отчёта службы обновления.")[:300]


def installed():
    try:
        return (BASE / "admin/protocol").read_text(encoding="ascii").strip() == PROTOCOL
    except (OSError, UnicodeError):
        return False


def data_root():
    return Path(os.environ.get("PILOT_DATA", "./data"))


def busy():
    return (
        any(
            (data_root() / name).exists()
            for name in ("update.request", "remove.request", "purge.request", "maintenance.lock")
        )
        or result().get("state") == "running"
    )


def _request(kind, target=None):
    if kind not in {"update", "remove", "purge"}:
        raise ValueError("Неизвестный тип запроса.")
    root = data_root()
    if busy():
        return False
    packet = {
        "action": kind,
        "id": secrets.token_hex(16),
        "time": int(time.time()),
        "commit": target.commit if target else "",
        "version": target.version if target else "",
    }
    # Publish a complete request atomically. PathExists must never fire on an empty file.
    temp = root / (".request-" + packet["id"])
    path = root / (kind + ".request")
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(json.dumps(packet).encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
        with (root / "request.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if busy():
                return False
            os.replace(temp, path)
        return packet["id"]
    finally:
        temp.unlink(missing_ok=True)


def request_update(target: Release | None = None):
    if target is not None:
        verify_target(target)
    return _request("update", target)


def request_removal():
    return _request("remove")


def request_purge():
    return _request("purge")
