"""Fixed-purpose systemd helper for FunPay Pilot. Stdlib only, never imports release code."""

import base64
import fcntl
import getpass
import hashlib
import json
import os
import pwd
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BASE = Path("/opt/funpay-pilot-dev")
UNITS = Path("/etc/systemd/system")
USER = "funpay-pilot-dev"
BOT = USER + ".service"
WATCH = USER + "-maintenance.path"
WORKER = USER + "-maintenance.service"
FILES = (BOT, WATCH, WORKER)
REPO = "https://github.com/wseinsshop-alt/-FunPay-Pilot.git"
DB = "pilot-dev.sqlite3"
STAMP = b"FunPay Pilot v1\n"
BUNDLED_AVATAR = "d7039be664b4647f61f7b2d49583a46196df55b2829b4e1162f22863bf0902b8"
AVATAR = "78e0388a1d3a1011387de763f409de0698ebfc79303911a83bd3d5161bfc26be"
FEATURES = (
    "PILOT_READ_ALLOWED",
    "PILOT_RAISE_ALLOWED",
    "PILOT_REVIEW_REPLIES_ALLOWED",
    "PILOT_BUYER_MESSAGES_ALLOWED",
    "PILOT_SUPPORT_TICKETS_ALLOWED",
    "PILOT_DELIVERY_ALLOWED",
    "PILOT_SLEEP_LOTS_ALLOWED",
)
ENV = {
    "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
    "LANG": "C.UTF-8",
    "PYTHONNOUSERSITE": "1",
    "PIP_DISABLE_PIP_VERSION_CHECK": "1",
    "PIP_NO_CACHE_DIR": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
}


class Failure(Exception):
    pass


def require(condition, message="Проверка безопасности установки не пройдена."):
    if not condition:
        raise Failure(message)


STEPS = (
    "Система и зависимости",
    "Настройки бота и окружение Python",
    "Проверка кода и плагинов",
    "Резервная копия и база данных",
    "Запуск и проверка Telegram",
)


def style(text, code):
    if sys.stdout.isatty() and "NO_COLOR" not in os.environ and os.getenv("TERM", "dumb") != "dumb":
        return f"\033[{code}m{text}\033[0m"
    return text


def step(i):
    label = style(f"{i:02}/05", "1;96")
    meter = ""
    if sys.stdout.isatty() and shutil.get_terminal_size().columns >= 60:
        meter = style("━" * (i * 2), "96") + style("─" * (10 - i * 2), "90") + "  "
    print(f"\n  {label}  {meter}{STEPS[i - 1]}", flush=True)


def complete(release_version, *, preview=False):
    if preview:
        print("\n  " + style("Версия " + release_version + "  ·  Предпросмотр завершён", "1;96"))
    else:
        print("\n  " + style("✓  Служба запущена  ·  Версия " + release_version, "1;92"))
        print("     Telegram подтвердил подключение.")
        print("     Отправьте " + style("/start", "1;96") + " в личном чате с ботом.")
        print("     Настройки  →  Golden Key  →  Добавить ключ")
        print("     Плагины    →  Аккаунт или Продажи")
    print()
    print("  " + style("MIT", "1;95") + "  ·  Kewanmov (Auto Ticket)")
    print("       ·  yungspiderq (OrdersDashboard)")
    print("       ·  funpayhub и Qvvonk (FunPayBotEngine)\n       ·  Qvvonk (FunPayParsers)")
    print("  Advanced Profile Stat  ·  @sidor0912, ориентир по статистике\n")


def verified_tests(output):
    """Report the runner's count without printing debug traces or test data."""
    matches = re.findall(rb"^Ran ([1-9][0-9]*) tests? in [0-9.]+s$", output, re.MULTILINE)
    require(len(matches) == 1, "Не удалось подтвердить запуск тестов. Установка остановлена.")
    return int(matches[0])


def atomic(path, data, mode=0o600):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".pilot-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            os.fchmod(fd, mode)
            stream.flush()
            os.fsync(fd)
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(tmp).unlink(missing_ok=True)


def safe(path, limit=1_000_000):
    st = path.lstat()
    require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_size <= limit)
    return path.read_bytes()


def version(src):
    raw = safe(src / "pilot" / "__init__.py", 8192).decode()
    found = re.findall(r'^__version__\s*=\s*["\x27](\d{1,8}\.\d{1,8}\.\d{1,8})["\x27]\s*$', raw, re.M)
    require(len(found) == 1, "Нет однозначной версии сборки.")
    return found[0]


def validate_job(job, now):
    require(
        isinstance(job, dict) and isinstance(job.get("id"), str) and re.fullmatch("[0-9a-f]{32}", job["id"])
    )
    require(type(job.get("created")) is int and 0 <= now - job["created"] <= 180)
    fields = {"action", "id", "created"}
    if job.get("action") == "update":
        fields.update(("sha", "version"))
        require(re.fullmatch("[0-9a-f]{40}", str(job.get("sha"))))
        require(re.fullmatch(r"\d{1,8}\.\d{1,8}\.\d{1,8}", str(job.get("version"))))
    else:
        require(job.get("action") == "remove")
    require(set(job) == fields)


def read_config(path):
    values = {}
    for line in safe(path, 16384).decode().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition("=")
        require(
            sep and re.fullmatch(r"PILOT_[A-Z_]+", key) and key not in values and value.isprintable(),
            "Некорректный bot.env. Файл сохранён.",
        )
        values[key] = value
    validate_config(values)
    return values


def validate_config(values):
    parts = values.get("PILOT_ADMINS", "").split(",")
    require(
        1 <= len(parts) <= 20 and all(re.fullmatch("[1-9][0-9]{0,15}", v) and int(v) < 2**52 for v in parts),
        "Проверьте Telegram ID администраторов.",
    )
    require(
        re.fullmatch(r"[1-9][0-9]{0,19}:[a-zA-Z0-9_-]{1,128}", values.get("PILOT_TOKEN", "")),
        "Проверьте формат токена Telegram.",
    )


def installation_config(path, enable_plugins=False, *, enable_sleep=False):
    """Existing server limits survive normal upgrades. No secrets in command arguments."""
    if path.exists():
        values = read_config(path)
        if not enable_plugins and not enable_sleep:
            print("     Сохраняем настройки из bot.env.")
            return values
    else:
        print("     Ввод скрыт. Для нескольких администраторов укажите ID через запятую, первым — владельца.")
        with open("/dev/tty", "w", encoding="utf-8", buffering=1) as tty:
            require(tty.isatty(), "Нужен интерактивный терминал.")
            values = {}
            for field, label in (
                ("PILOT_ADMINS", "1/2 · Ваш Telegram ID"),
                ("PILOT_TOKEN", "2/2 · Токен от @BotFather"),
            ):
                while True:
                    entry = getpass.getpass(f"     {label}  ›  ", stream=tty).strip()
                    if field == "PILOT_ADMINS":
                        entry = ",".join(dict.fromkeys(v.strip() for v in entry.split(",")))
                    values[field] = entry
                    try:
                        validate_config({"PILOT_TOKEN": "1:pending", **values})
                    except Failure as error:
                        print("     " + str(error))
                    else:
                        break
        validate_config(values)
    if enable_sleep:
        print("     Разрешены чтение FunPay и управление лотами во сне. Остальные разрешения сохранены.")
        values.update(PILOT_READ_ALLOWED="1", PILOT_SLEEP_LOTS_ALLOWED="1")
        return values
    print("     Доступ к настройкам семи плагинов разрешён. Переключатели находятся в Telegram.")
    values.update(dict.fromkeys(FEATURES, "1"))
    return values


def copy_source(src, dest):
    dest.mkdir(mode=0o755)
    dest.chmod(0o755)
    for folder in ("pilot", "deploy", "tests", "docs"):
        origin = src / folder
        require(not origin.is_symlink() and origin.is_dir())
        (dest / folder).mkdir()
        (dest / folder).chmod(0o755)
        for file in origin.iterdir():
            if file.name.startswith(".") or file.name == "__pycache__":
                continue
            require(
                file.suffix in {".py", ".sql", ".md", ".txt", ".path", ".service"} and not file.is_symlink()
            )
            atomic(dest / folder / file.name, safe(file), 0o644)
    for name in ("install.sh", "uninstall.sh", "requirements.lock", "README.md"):
        atomic(dest / name, safe(src / name), 0o755 if name.endswith(".sh") else 0o644)
    # The 1.2 updater reserves assets/avatar.jpg for a different, pinned digest.
    avatar = src / "assets/pilot.jpg"
    if not avatar.is_file():
        avatar = src / "assets/avatar.jpg"
    if avatar.is_file():
        require(not avatar.parent.is_symlink())
        image = safe(avatar)
        require(hashlib.sha256(image).hexdigest() in {AVATAR, BUNDLED_AVATAR})
        (dest / "assets").mkdir()
        (dest / "assets").chmod(0o755)
        atomic(dest / "assets/avatar.jpg", image, 0o644)


class Manager:
    def __init__(self, base=BASE, units=UNITS):
        self.base = base
        self.units = units
        self.data = base / "data"
        self.current = base / "current"
        self.env = base / "bot.env"
        self.hold = base / "hold"
        self.marker = base / ".pilot-install"
        self.releases = base / "releases"
        self.backups = base / "backups"
        self.requests = base / "requests"
        self.admin = base / "admin"
        self.uid = self.gid = None

    def system(self, *args, check=True):
        return subprocess.run(["systemctl", *args], check=check, env=ENV, timeout=160).returncode

    def owner(self, path, mode):
        require(not path.is_symlink())
        os.chown(path, self.uid, self.gid, follow_symlinks=False)
        path.chmod(mode)

    def verify_root(self, install=False):
        require(not self.base.is_symlink() and self.base.resolve() == self.base)
        if self.base.exists():
            st = self.base.stat()
            require(st.st_uid == 0 and not st.st_mode & 0o022)
        for path in (
            self.data,
            self.admin,
            self.env,
            self.releases,
            self.backups,
            self.requests,
            self.hold,
            self.marker,
        ):
            require(not path.is_symlink())
        if self.marker.exists():
            require(safe(self.marker) == STAMP)
        else:
            require(install, "Установка Pilot не найдена.")
            if self.base.exists() and any(self.base.iterdir()):
                require(
                    self.current.is_symlink() and self.env.is_file() and self.data.is_dir(),
                    "Каталог занят. Установка остановлена.",
                )
        if self.current.is_symlink():
            prev = self.current.resolve(strict=True)
            require(prev.parent == self.releases and prev.name.startswith("build."))
        else:
            require(not self.current.exists())
        for name in FILES:
            path = self.units / name
            require(not path.is_symlink())
            if path.exists():
                require(str(self.base).encode() in safe(path), "Имя службы занято другой установкой.")

    def account(self, install):
        try:
            user = pwd.getpwnam(USER)
        except KeyError:
            require(install)
            subprocess.run(
                [
                    "useradd",
                    "--system",
                    "--user-group",
                    "--no-create-home",
                    "--home-dir",
                    str(self.base),
                    "--shell",
                    "/usr/sbin/nologin",
                    USER,
                ],
                check=True,
                env=ENV,
            )
            user = pwd.getpwnam(USER)
            atomic(self.base / ".created-user", b"1\n")
        require(
            user.pw_uid > 0
            and user.pw_shell in ("/usr/sbin/nologin", "/sbin/nologin")
            and user.pw_dir in (str(self.base), "/home/" + USER, "/nonexistent"),
            "Проверьте служебную учётную запись Pilot.",
        )
        self.uid, self.gid = user.pw_uid, user.pw_gid

    def setup(self):
        self.verify_root(install=True)
        for directory, mode in (
            (self.base, 0o755),
            (self.releases, 0o755),
            (self.admin, 0o755),
            (self.backups, 0o700),
        ):
            directory.mkdir(exist_ok=True)
            directory.chmod(mode)
        self.account(True)
        self.requests.mkdir(exist_ok=True)
        self.owner(self.requests, 0o700)
        atomic(self.marker, STAMP)

    def status(self, job, state):
        atomic(self.base / "status.json", json.dumps({"id": job["id"], "state": state}).encode(), 0o644)

    def as_bot(self, release, *args, capture=False, timeout=180):
        env = {
            **ENV,
            "HOME": "/nonexistent",
            "PILOT_DEV_DATA": str(self.data),
            "PILOT_KEY_FILE": str(self.data / "stock.key"),
        }
        return subprocess.run(
            [str(release / "venv/bin/python"), "-B", *args],
            capture_output=capture,
            cwd=release / "src",
            env=env,
            user=self.uid,
            group=self.gid,
            extra_groups=[],
            check=True,
            timeout=timeout,
            umask=0o077,
        )

    def build(self, src):
        release = Path(tempfile.mkdtemp(dir=self.releases, prefix="build."))
        release.chmod(0o755)
        try:
            copy_source(src, release / "src")
            version(release / "src")
            lock = release / "src/requirements.lock"
            lines = safe(lock).decode().splitlines()
            require(
                lines
                and all(
                    re.fullmatch(r"[A-Za-z0-9._-]+==[A-Za-z0-9.]+(?: --hash=sha256:[0-9a-f]{64})+", line)
                    for line in lines
                ),
                "Зависимости должны быть закреплены хешами.",
            )
            subprocess.run(
                [sys.executable, "-I", "-m", "venv", str(release / "venv")],
                check=True,
                env=ENV,
                timeout=90,
                umask=0o022,
            )
            subprocess.run(
                [
                    str(release / "venv/bin/python"),
                    "-I",
                    "-m",
                    "pip",
                    "install",
                    "--quiet",
                    "--only-binary=:all:",
                    "--require-hashes",
                    "-r",
                    str(lock),
                ],
                check=True,
                env=ENV,
                timeout=420,
                umask=0o022,
            )
            self.as_bot(release, "-m", "pip", "check", capture=True)
            print("     " + style("✓", "1;92") + "  Зависимости проверены")
            step(3)
            require(len(list((release / "src/tests").glob("test_*.py"))) >= 3, "Нет тестов.")
            try:
                result = self.as_bot(
                    release, "-m", "unittest", "discover", "-s", "tests", "-q", capture=True, timeout=300
                )
            except subprocess.CalledProcessError:
                raise Failure(
                    "Тесты не пройдены. Выполните python3 -m unittest discover -s tests -v в окружении проекта."
                ) from None
            count = verified_tests(result.stderr)
            print("     " + style("✓", "1;92") + f"  Все проверки пройдены · {count}")
            return release
        except BaseException:
            shutil.rmtree(release)
            raise

    def configure(self, values):
        settings = {
            **values,
            "PILOT_DEV_DATA": str(self.data),
            "PILOT_KEY_FILE": str(self.data / "stock.key"),
            "PILOT_AVATAR_FILE": str(self.data / "avatar.jpg"),
        }
        validate_config(settings)
        atomic(self.env, "".join(f"{k}={v}\n" for k, v in settings.items()).encode())

    def stage_data(self, release, backup):
        """The old directory stays under root-only backup until the new service is healthy."""
        self.data.mkdir()
        original = backup / "data"
        if original.exists():
            for item in original.iterdir():
                st = item.lstat()
                require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1, "Недопустимый файл в каталоге данных.")
                shutil.copyfile(item, self.data / item.name, follow_symlinks=False)
        key = self.data / "stock.key"
        if not key.exists():
            require(
                not (self.data / DB).exists(), "Утерян существующий ключ шифрования. Автозамена запрещена."
            )
            atomic(key, base64.urlsafe_b64encode(secrets.token_bytes(32)) + b"\n")
        avatars = [release / "src/assets/avatar.jpg"]
        if self.base == BASE and os.geteuid() == 0:
            avatars.append(Path("/root/funpay-pilot-avatar.jpg"))
        for avatar in avatars:
            if avatar.is_file() and not avatar.is_symlink() and avatar.stat().st_size <= 1_000_000:
                data = safe(avatar)
                if hashlib.sha256(data).hexdigest() in {AVATAR, BUNDLED_AVATAR}:
                    atomic(self.data / "avatar.jpg", data)
                    break
        for path in self.data.iterdir():
            self.owner(path, 0o600)
        self.owner(self.data, 0o700)
        self.as_bot(release, "-m", "pilot", "prepare")

    def switch(self, target):
        if target is None:
            self.current.unlink(missing_ok=True)
            return
        require(target.is_dir() and target.resolve().parent == self.releases)
        link = self.base / (".next-" + secrets.token_hex(8))
        link.symlink_to(target)
        os.replace(link, self.current)

    def install_files(self, release):
        src = release / "src"
        atomic(self.admin / "manager.py", safe(src / "deploy/manager.py"), 0o644)
        atomic(self.admin / "uninstall.sh", safe(src / "uninstall.sh"), 0o755)
        for name in FILES:
            atomic(self.units / name, safe(src / "deploy" / name), 0o644)
        self.system("daemon-reload")
        self.system("enable", BOT, WATCH)
        self.system("start", WATCH)

    def start(self):
        self.system("restart", BOT)
        self.system("is-active", "--quiet", BOT)

    def activate(self, release, job, config=None):
        require(not self.hold.exists(), "Сначала завершите откат предыдущей установки.")
        previous = self.current.resolve(strict=True) if self.current.is_symlink() else None
        existing = (self.units / BOT).is_file()
        backup = self.backups / job["id"]
        backup.mkdir(mode=0o700)
        managed = [
            self.env,
            self.admin / "manager.py",
            self.admin / "uninstall.sh",
            *(self.units / name for name in FILES),
        ]
        for path in managed:
            if path.exists():
                atomic(backup / path.name, safe(path))
        prior = {
            "previous": previous.name if previous else None,
            "had_data": self.data.exists(),
            "had_unit": existing,
            "install": config is not None,
        }
        atomic(backup / "state", json.dumps(prior).encode())
        atomic(self.hold, job["id"].encode())
        try:
            if existing:
                self.system("stop", BOT)
            if self.data.exists():
                os.replace(self.data, backup / "data")
            if config is not None:
                self.configure(config)
            self.stage_data(release, backup)
            self.status(job, "activating")
            self.switch(release)
            if config is not None:
                self.install_files(release)
            step(5)
            self.start()
            self.status(job, "ok")
            self.hold.unlink()
        except BaseException:
            self.rollback(job)
            raise
        return backup

    def rollback(self, job):
        require(safe(self.hold).decode() == job["id"])
        backup = self.backups / job["id"]
        require(not backup.is_symlink() and backup.is_dir())
        state = json.loads(safe(backup / "state"))
        try:
            if (self.units / BOT).exists():
                self.system("stop", BOT)
            if (backup / "data").exists():
                if self.data.exists():
                    os.replace(self.data, backup / "failed-data")
                os.replace(backup / "data", self.data)
            elif not state["had_data"] and self.data.exists():
                os.replace(self.data, backup / "failed-data")
            prev = state["previous"]
            if prev:
                require(re.fullmatch(r"build\.[a-zA-Z0-9_-]+", prev))
            self.switch(self.releases / prev if prev else None)
            if state["install"]:
                if not (backup / WATCH).exists() and (self.units / WATCH).exists():
                    self.system("disable", "--now", WATCH)
                if not state["had_unit"] and (self.units / BOT).exists():
                    self.system("disable", BOT)
                for path in (
                    self.env,
                    self.admin / "manager.py",
                    self.admin / "uninstall.sh",
                    *(self.units / n for n in FILES),
                ):
                    saved = backup / path.name
                    if saved.exists():
                        atomic(path, safe(saved), 0o600 if path == self.env else 0o644)
                    else:
                        path.unlink(missing_ok=True)
                self.system("daemon-reload")
            if state["had_unit"] and prev:
                self.start()
            self.status(job, "rollback" if prev else "aborted")
            self.hold.unlink()
        except BaseException:
            self.status(job, "failed")
            raise Failure(
                "Не удалось подтвердить восстановление. Сохранены данные и журнал отката."
            ) from None

    def space(self):
        need = sum(p.lstat().st_size for p in self.data.iterdir()) if self.data.exists() else 0
        require(
            shutil.disk_usage(self.base).free > 400 * 1024 * 1024 + need * 2,
            "Мало места для новой версии и копии.",
        )

    def install(self, src, *, enable_plugins=False, enable_sleep=False):
        self.setup()
        if self.hold.exists():
            jobid = safe(self.hold).decode()
            require(re.fullmatch("[0-9a-f]{32}", jobid))
            self.rollback({"id": jobid})
        self.space()
        step(2)
        config = installation_config(self.env, enable_plugins, enable_sleep=enable_sleep)
        release = self.build(src)
        step(4)
        backup = self.activate(release, {"id": secrets.token_hex(16)}, config)
        complete(version(release / "src"))
        if (backup / "data").exists():
            print(f"     Копия данных  {backup}")
        print(f"     Уведомления об авторстве  {self.current}/src/docs/THIRD_PARTY_NOTICES.txt\n")

    def checkout(self, src, job):
        subprocess.run(
            [
                "git",
                "clone",
                "--quiet",
                "--branch",
                "main",
                "--single-branch",
                "--depth",
                "1",
                REPO,
                str(src),
            ],
            check=True,
            env=ENV,
            timeout=120,
        )
        actual = (
            subprocess.check_output(["git", "-C", str(src), "rev-parse", "HEAD"], env=ENV, timeout=10)
            .decode()
            .strip()
        )
        require(
            actual == job["sha"] and version(src) == job["version"],
            "Состав main изменился. Повторите проверку.",
        )
        require(
            tuple(map(int, version(src).split(".")))
            > tuple(map(int, version(self.current / "src").split("."))),
            "Доступно только обновление на более новую версию.",
        )

    def request(self):
        self.verify_root()
        self.account(False)
        incoming = self.requests / "request.json"
        if not incoming.exists() and not incoming.is_symlink():
            return
        taken = self.base / (".job-" + secrets.token_hex(8))
        os.replace(incoming, taken)
        try:
            st = taken.lstat()
            require(
                st.st_uid == self.uid and stat.S_ISREG(st.st_mode) and st.st_size <= 1024 and st.st_nlink <= 2
            )
            job = json.loads(taken.read_bytes())
            validate_job(job, int(time.time()))
        finally:
            if not taken.is_dir() or taken.is_symlink():
                taken.unlink(missing_ok=True)
        require(not self.hold.exists())
        if job["action"] == "remove":
            self.uninstall()
            return
        self.status(job, "preparing")
        try:
            self.space()
            with tempfile.TemporaryDirectory() as d:
                src = Path(d) / "repo"
                self.checkout(src, job)
                release = self.build(src)
        except BaseException:
            self.status(job, "aborted")
            raise
        self.activate(release, job)

    def uninstall(self):
        self.verify_root()
        require(not self.hold.exists(), "Сначала завершите обслуживание Pilot.")
        require(shutil.rmtree.avoids_symlink_attacks)
        for path in (self.data, self.requests, self.backups, self.releases):
            require(not os.path.ismount(path))
        self.system("disable", "--now", WATCH)
        self.system("disable", "--now", BOT)
        require(
            self.system("is-active", "--quiet", BOT, check=False) in (3, 4), "Не удалось остановить Pilot."
        )
        for name in FILES:
            (self.units / name).unlink(missing_ok=True)
        self.system("daemon-reload")
        created = (self.base / ".created-user").exists()
        if created:
            self.account(False)
            require(pwd.getpwnam(USER).pw_dir == str(self.base))
        shutil.rmtree(self.base)
        if created:
            subprocess.run(["userdel", USER], check=True, env=ENV)
        print("  ✓  Установка FunPay Pilot удалена.")


def main():
    if sys.argv[1:] == ["preview"]:
        for i in range(2, 6):
            step(i)
        complete(version(Path(__file__).resolve().parents[1]), preview=True)
        return
    require(os.geteuid() == 0, "Запустите через sudo.")
    os.umask(0o077)
    manager = Manager()
    with open("/run/funpay-pilot-dev-install.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Failure("Обслуживание Pilot уже выполняется.") from None
        if sys.argv[1:] in (["install"], ["install", "--enable-plugins"], ["install", "--enable-sleep"]):
            manager.install(
                Path(__file__).resolve().parents[1],
                enable_plugins="--enable-plugins" in sys.argv[2:],
                enable_sleep="--enable-sleep" in sys.argv[2:],
            )
        elif sys.argv[1:] == ["request"]:
            manager.request()
        elif sys.argv[1:] == ["uninstall"]:
            manager.verify_root()
            print(
                f"  Будут удалены только файлы установки Pilot в {BASE}, включая склады, ключи и локальные копии."
            )
            with open("/dev/tty", encoding="utf-8") as tty:
                print("  Для подтверждения введите УДАЛИТЬ PILOT  ›  ", end="", flush=True)
                if tty.readline().strip() != "УДАЛИТЬ PILOT":
                    print("Отмена.")
                    return
            manager.uninstall()
        else:
            raise Failure("Неизвестный режим.")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        raise SystemExit("\n  ×  Установка прервана.") from None
    except Failure as exc:
        raise SystemExit("  ×  " + str(exc)) from None
    except Exception as exc:
        raise SystemExit(
            f"  ×  Ошибка {type(exc).__name__}. Проверьте журнал службы Pilot и status.json."
        ) from None
