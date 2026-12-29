"""Fixed-path system worker installed by install.sh, never replaced by a Telegram update."""

import fcntl
import hashlib
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

if __package__:
    from pilot import release
else:
    # -I excludes the working directory. Load the root-owned, installed protocol, never the download.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import release

SERVICE = "funpay-pilot"
UNIT = SERVICE + ".service"
WATCH = SERVICE + "-update.path"
UPDATE = SERVICE + "-update.service"
UNITS = (UNIT, WATCH, UPDATE)
BASE = Path("/opt/funpay-pilot")
CONFIG = Path("/etc/funpay-pilot")
DATA = Path("/var/lib/funpay-pilot")
BACKUPS = Path("/var/backups/funpay-pilot")
UNIT_DIR = Path("/etc/systemd/system")
HELPER = Path("/usr/local/sbin/funpay-pilot-update")
CONTROL = Path("/usr/local/sbin/funpay-pilot-ctl")
LOCK = Path("/run/funpay-pilot-update.lock")
AVATAR_HASH = "78e0388a1d3a1011387de763f409de0698ebfc79303911a83bd3d5161bfc26be"
SAFE_ENV = {
    "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
    "LANG": "C.UTF-8",
    "PYTHONDONTWRITEBYTECODE": "1",
    "HOME": "/nonexistent",
}
PROTOCOL = "2"


class Failure(RuntimeError):
    """Fixed public message for the status file and journal."""


def atomic(path, data, mode=0o600):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".pilot-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            os.fchmod(stream.fileno(), mode)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def safe_read(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit or info.st_nlink != 1:
            raise Failure("Файл не прошёл проверку.")
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise Failure("Файл слишком большой.")
        return data


def file_hash(path):
    return hashlib.sha256(safe_read(path, 2_000_000)).hexdigest()


def parse_request(data, action, now):
    try:
        r = json.loads(data)
        if (
            not isinstance(r, dict)
            or set(r) != {"id", "time", "action", "commit", "version"}
            or r["action"] != action
            or action not in ("update", "remove", "purge")
            or type(r["time"]) is not int
            or not 0 <= now - r["time"] <= 300
            or not re.fullmatch("[0-9a-f]{32}", r["id"])
        ):
            raise ValueError
        if action == "update":
            release.Release(r["commit"], r["version"])
        elif r["commit"] or r["version"]:
            raise ValueError
        return r
    except (ValueError, TypeError, KeyError):
        raise Failure("Недействительный или просроченный запрос.") from None


def take_request():
    for action in ("update", "remove", "purge"):
        path = DATA / (action + ".request")
        if not path.exists() and not path.is_symlink():
            continue
        try:
            return parse_request(safe_read(path, 1024), action, int(time.time()))
        finally:
            path.unlink(missing_ok=True)
    return None


def report(request, state, message):
    packet = {**request, "state": state, "time": int(time.time()), "message": message}
    atomic(BASE / "update-status", json.dumps(packet, ensure_ascii=False).encode(), 0o644)


def systemctl(*args, check=True):
    return subprocess.run(
        ["/usr/bin/systemctl", *args],
        env=SAFE_ENV,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        timeout=140,
        check=check,
        text=True,
    ).stdout.strip()


def process(
    user, argv, *, cwd="/", env=None, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL, timeout=120
):
    identity = pwd.getpwnam(user)
    if not identity.pw_uid:
        raise Failure("Команда приложения требует непривилегированного пользователя.")
    return subprocess.run(
        argv,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        cwd=cwd,
        env={**SAFE_ENV, **(env or {})},
        timeout=timeout,
        check=True,
        user=identity.pw_uid,
        group=identity.pw_gid,
        extra_groups=(),
    )


def service_env():
    return {"PILOT_DATA": str(DATA), "PILOT_KEY_FILE": str(CONFIG / "stock.key")}


def python():
    return str(BASE / "venv/bin/python")


def app(path, command, *, env=None, stdout=subprocess.DEVNULL):
    return process(
        SERVICE,
        [python(), "-B", "-m", "pilot", command],
        cwd=path,
        env={**service_env(), **(env or {})},
        stdout=stdout,
    )


def build(source, commit):
    """Create a clean, immutable application directory. No shell scripts from the checkout are run."""
    if not release.SHA.fullmatch(commit):
        raise Failure("Недействительный коммит.")
    if safe_read(source / "deploy/protocol", 16).decode().strip() != PROTOCOL or file_hash(
        source / "requirements.lock"
    ) != file_hash(BASE / "admin/requirements.lock"):
        raise Failure("Системные файлы или зависимости изменились. Требуется проверенный install.sh.")
    path = Path(tempfile.mkdtemp(dir=BASE / "releases", prefix="build."))
    try:
        for folder in ("pilot", "tests", "deploy"):
            src = source / folder
            if src.is_symlink() or not src.is_dir():
                raise Failure("В релизе отсутствует обязательный каталог.")
            (path / folder).mkdir(mode=0o755)
            (path / folder).chmod(0o755)
            for item in src.iterdir():
                if item.name == "__pycache__" or item.name.startswith("."):
                    continue
                if item.is_symlink() or not item.is_file():
                    raise Failure("Ссылки и специальные файлы в релизе запрещены.")
                if folder == "deploy" or item.suffix in {".sql", ".py"}:
                    atomic(path / folder / item.name, safe_read(item, 2_000_000), 0o644)
        if not all(
            (path / name).is_file()
            for name in (
                "pilot/__main__.py",
                "pilot/schema.sql",
                "tests/test_core.py",
                "tests/test_transport.py",
            )
        ):
            raise Failure("Неполная сборка приложения.")
        for name in ("requirements.lock", "install.sh", "uninstall.sh"):
            atomic(path / name, safe_read(source / name, 100_000), 0o644)
        atomic(path / ".commit", (commit + "\n").encode(), 0o644)
        (path / "assets").mkdir(mode=0o755)
        (path / "assets").chmod(0o755)
        # Keep a private local asset across public code updates.
        for avatar in (
            CONFIG / "avatar.jpg",
            source / "assets/avatar.jpg",
            BASE / "current/assets/avatar.jpg",
        ):
            if not avatar.exists():
                continue
            data = safe_read(avatar, 100_000)
            if hashlib.sha256(data).hexdigest() != AVATAR_HASH:
                raise Failure("Неверная контрольная сумма аватара.")
            atomic(path / "assets/avatar.jpg", data, 0o644)
            break
        path.chmod(0o755)
        return path
    except BaseException:
        shutil.rmtree(path)
        raise


def test_release(path):
    stage = "проверка зависимостей pip"
    try:
        process("nobody", [python(), "-m", "pip", "check"], cwd=path, timeout=30)
        stage = "офлайн-тесты deploy/offline.py"
        # Never pass bot.env to the suite. Unit tests use only temporary directories and mocks.
        process(
            "nobody",
            [python(), "-I", "-B", "deploy/offline.py"],
            cwd=path,
            stdout=None,
            stderr=None,
            timeout=150,
        )
        if (path / "assets/avatar.jpg").exists():
            stage = "проверка JPEG"
            app(path, "check-avatar")
    except subprocess.TimeoutExpired:
        raise Failure(f"Истекло время проверки — {stage}.") from None
    except subprocess.CalledProcessError as exc:
        raise Failure(f"Ошибка на этапе «{stage}» (код {exc.returncode}).") from None
    except (OSError, KeyError, subprocess.SubprocessError):
        raise Failure(f"Не удалось запустить этап «{stage}».") from None


def current():
    link = BASE / "current"
    if not link.is_symlink():
        if link.exists():
            raise Failure("Недопустимый каталог current.")
        return None
    target = link.resolve(strict=True)
    if target.parent != BASE / "releases" or not target.name.startswith("build."):
        raise Failure("Неизвестный каталог установленной версии.")
    return target


def switch(path):
    if path is None:
        (BASE / "current").unlink(missing_ok=True)
        return
    if path.parent != BASE / "releases" or path.is_symlink() or not path.is_dir():
        raise Failure("Недопустимый каталог приложения.")
    tmp = BASE / ".current-next"
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(path)
    os.replace(tmp, BASE / "current")


def save_database():
    if not (DATA / "pilot.sqlite3").exists():
        return None
    dest = BACKUPS / f"pilot-{time.time_ns()}.enc"
    try:
        with dest.open("xb") as stream:
            dest.chmod(0o600)
            process(SERVICE, [python(), "-I", str(BASE / "admin/database.py"), "save"], stdout=stream)
            stream.flush()
            os.fsync(stream.fileno())
        if dest.stat().st_size < 100:
            raise Failure("Пустая резервная копия.")
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    return dest


def restore_database(path):
    if path.parent != BACKUPS or not re.fullmatch(r"pilot-[0-9]+\.enc", path.name) or path.is_symlink():
        raise Failure("Неверное имя резервной копии.")
    with path.open("rb") as stream:
        process(SERVICE, [python(), "-I", str(BASE / "admin/database.py"), "restore"], stdin=stream)


def prune(keep=5):
    copies = sorted(p for p in BACKUPS.iterdir() if re.fullmatch(r"pilot-[0-9]+\.enc", p.name))
    for path in copies[: max(0, len(copies) - keep)]:
        path.unlink()


def verify_ready(target, start, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pid = systemctl("show", "--property=MainPID", "--value", UNIT)
        if pid.isdigit() and int(pid) > 0 and systemctl("is-active", UNIT, check=False) == "active":
            try:
                status = json.loads(safe_read(DATA / "ready.json", 2048))
                if (
                    status["pid"] == int(pid)
                    and status["version"] == target.version
                    and status["commit"] == target.commit
                    and start <= status["time"] <= time.time() + 1
                    and re.fullmatch(r"[a-zA-Z0-9_]{1,64}", status["username"])
                ):
                    return status["username"]
            except (OSError, ValueError, KeyError, TypeError):
                pass
        time.sleep(1)
    raise Failure("Служба не подтвердила запуск нужной версии и готовность Telegram.")


@contextmanager
def file_lock(path, *, blocking=False):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Failure("Недопустимый файл блокировки.")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            raise Failure("Уже выполняется другая операция.") from None
        yield
    finally:
        os.close(fd)


@contextmanager
def idle_database():
    # The unprivileged user owns both locks. Do not create a root-owned lock in its data directory.
    for name in ("bot.lock", "operator.lock"):
        path = DATA / name
        if not path.exists():
            process(SERVICE, ["/usr/bin/touch", "--", str(path)])
    with file_lock(DATA / "bot.lock"), file_lock(DATA / "operator.lock"):
        yield


def start_and_verify(target):
    (DATA / "ready.json").unlink(missing_ok=True)
    start = int(time.time())
    systemctl("reset-failed", UNIT, check=False)
    systemctl("start", UNIT)
    if target is not None:
        return verify_ready(target, start)
    # Legacy services lack the new handshake. Never report a verified upgrade on this path.
    if systemctl("is-active", UNIT, check=False) != "active":
        raise Failure("Не удалось запустить прежнюю службу.")
    return ""


def installed_release(path):
    if path and (path / ".commit").exists():
        return release.Release(
            safe_read(path / ".commit", 64).decode().strip(),
            release.parse_version(safe_read(path / "pilot/__init__.py", 4096)),
        )
    return None


def write_journal(old, db, was_running, request):
    journal = {
        "old": old.name if old else None,
        "db": db.name if db else None,
        "running": was_running,
        "request": request,
    }
    atomic(BASE / "recovery.json", json.dumps(journal).encode())


def recover(*, undo=None):
    journal = json.loads(safe_read(BASE / "recovery.json", 2048))
    name = journal["old"]
    if name and not re.fullmatch(r"build\.[A-Za-z0-9_-]+", name):
        raise Failure("Неверный каталог восстановления.")
    old = BASE / "releases" / name if name else None
    systemctl("stop", UNIT, check=False)
    with idle_database():
        if journal["db"]:
            restore_database(BACKUPS / journal["db"])
        switch(old)
        if undo:
            undo()
    if old and journal["running"]:
        start_and_verify(installed_release(old))
    report(journal["request"], "rollback", "Обновление не применено. Предыдущее состояние восстановлено.")
    (BASE / "recovery.json").unlink()
    (DATA / "maintenance.lock").unlink(missing_ok=True)


def activate(path, target, request, *, provision=None, undo=None):
    """Stop writers, back up before migration, then switch and verify. No live work before commit."""
    old = current()
    running = systemctl("is-active", UNIT, check=False) == "active"
    if installed_release(path) != target:
        raise Failure("Файлы релиза не соответствуют подтверждённой версии.")
    if (BASE / "recovery.json").exists():
        raise Failure("Есть незавершённое восстановление.")
    report(request, "running", "Остановка операций, резервная копия и проверка запуска…")
    write_journal(old, None, running, request)
    try:
        atomic(DATA / "maintenance.lock", b"maintenance\n", 0o644)
        if running or old:
            systemctl("stop", UNIT)
        with idle_database():
            db = save_database()
            write_journal(old, db, running, request)
            if provision:
                provision(path)
            app(path, "check")
            switch(path)
        username = start_and_verify(target)
        if systemctl("is-enabled", UNIT) != "enabled" or systemctl("is-active", WATCH) != "active":
            raise Failure("Автозапуск или наблюдение за обновлениями не подтверждено.")
        report(request, "ok", f"Версия {target.version} · {target.commit[:10]} запущена. Telegram готов.")
        (BASE / "recovery.json").unlink()
    except Exception as exc:
        try:
            recover(undo=undo)
        except Exception:
            report(
                request, "failed", "Ошибка отката. Обработка остановлена. Проверьте копию и журнал службы."
            )
            raise Failure("Не удалось завершить восстановление.") from None
        raise Failure("Проверка обновления не пройдена. Выполнен откат.") from exc
    (DATA / "maintenance.lock").unlink(missing_ok=True)
    try:
        prune()
        for other in (BASE / "releases").iterdir():
            if (
                other not in (old, path)
                and re.fullmatch(r"build\.[A-Za-z0-9_-]+", other.name)
                and not other.is_symlink()
                and (other / ".commit").is_file()
            ):
                shutil.rmtree(other)
    except OSError:
        print("Не удалось очистить часть старых копий.", file=sys.stderr)
    return username


def update(request):
    target = release.Release(request["commit"], request["version"])
    old = current()
    local = installed_release(old)
    if (
        local is None
        or release.version_tuple(target.version) <= release.version_tuple(local.version)
        or local.commit == target.commit
    ):
        raise Failure("Нет подтверждённого нового релиза. Повторите проверку версии.")
    report(request, "running", "Сверка main, зависимостей и офлайн-тесты…")
    with tempfile.TemporaryDirectory(dir=BASE, prefix=".fetch-") as directory:
        source = Path(directory)
        release.fetch_release(source, expected=target, checkout=True)
        path = build(source, target.commit)
    try:
        test_release(path)
        if release.main_ref(BASE) != target.commit:
            raise Failure("Ветка main изменилась во время тестов. Подтвердите новый релиз.")
        activate(path, target, request)
    finally:
        if current() != path and not (BASE / "recovery.json").exists():
            shutil.rmtree(path)


def owned_directories():
    paths = (BASE, CONFIG, DATA, BACKUPS)
    for path in paths:
        if path.is_symlink() or path.resolve() != path or not path.is_dir() or path.is_mount():
            raise Failure("Нестандартный путь проекта. Удаление остановлено.")
    if safe_read(BASE / "admin/protocol", 16).strip() != PROTOCOL.encode():
        raise Failure("Установка не распознана.")
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        target = Path(line.split()[4])
        if any(path in target.parents for path in paths):
            raise Failure("Обнаружена вложенная точка монтирования. Удаление остановлено.")
    return paths


def remove(*, data):
    paths = owned_directories()
    old = current()
    if not old:
        raise Failure("Не удалось найти текущую установку.")
    systemctl("stop", UNIT)
    try:
        with idle_database():
            app(old, "idle-check")
    except Exception:
        systemctl("start", UNIT)
        raise Failure("Есть незавершённые операции или база недоступна. Удаление отменено.") from None
    systemctl("disable", "--now", WATCH)
    systemctl("disable", UNIT)
    # No externally controlled path, prefix, glob or shell command is used here.
    for name in UNITS:
        (UNIT_DIR / name).unlink(missing_ok=True)
    systemctl("daemon-reload")
    for command in (HELPER, CONTROL):
        command.unlink(missing_ok=True)
    created = (CONFIG / ".created-user").is_file()
    for path in paths if data else (BASE,):
        shutil.rmtree(path)
    if data and created:
        subprocess.run(["/usr/sbin/userdel", SERVICE], env=SAFE_ENV, check=True)
    print(
        "Локальная установка удалена."
        if data
        else "Службы и код удалены. Конфигурация, база и копии сохранены."
    )


def handle():
    if (BASE / "recovery.json").exists():
        recover()
        return
    request = take_request()
    if not request:
        return
    try:
        if request["action"] == "update":
            update(request)
        elif request["action"] == "remove":
            remove(data=True)
        else:
            prune(keep=0)
            report(request, "ok", "Управляемые зашифрованные резервные копии удалены.")
    except Exception as exc:
        if BASE.is_dir():
            try:
                status = json.loads(safe_read(BASE / "update-status", 4096))
            except (OSError, ValueError, Failure):
                status = {}
            if status.get("id") != request["id"] or status.get("state") not in {"rollback", "failed"}:
                msg = (
                    str(exc)
                    if isinstance(exc, (Failure, release.ReleaseError))
                    else "Ошибка службы. Проверьте журнал."
                )
                report(request, "failed", msg)
        raise


def main():
    if os.geteuid() != 0 or sys.argv[1:] not in ([], ["--uninstall"]):
        return 2
    os.umask(0o077)
    try:
        with file_lock(LOCK, blocking=True):
            if sys.argv[1:]:
                if input("Удалить службы и код FunPay Pilot? Введите УДАЛИТЬ: ") != "УДАЛИТЬ":
                    return 0
                erase = (
                    input("Удалить также базу, ключи, токен и копии? Введите УДАЛИТЬ ДАННЫЕ: ")
                    == "УДАЛИТЬ ДАННЫЕ"
                )
                remove(data=erase)
            else:
                handle()
        return 0
    except (Failure, release.ReleaseError) as exc:
        print(str(exc), file=sys.stderr)
    except Exception:
        print("Локальная операция не завершена. Проверьте состояние службы.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
