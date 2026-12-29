"""Read the trusted main ref. This module is also installed separately by the system administrator.

Only the standard library is used here. Reading the version never imports the downloaded package.
"""

import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

REPOSITORY = "https://github.com/wseinsshop-alt/-FunPay-Pilot.git"
REF = "refs/heads/main"
SHA = re.compile(r"[0-9a-f]{40}")
VERSION_PATTERN = re.compile(r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}")


class ReleaseError(RuntimeError):
    """Public, secret-free error for the update menu."""


def version_tuple(value):
    if not isinstance(value, str) or not VERSION_PATTERN.fullmatch(value):
        raise ValueError("Неверный номер стабильной версии")
    return tuple(map(int, value.split(".")))


def parse_version(data):
    if len(data) > 4096:
        raise ReleaseError("Слишком большой файл версии.")
    matches = re.findall(rb"""^VERSION = __version__ = (['"])([0-9.]+)\1$""", data, re.M)
    if len(matches) != 1:
        raise ReleaseError("Не удалось однозначно определить версию main.")
    value = matches[0][1].decode("ascii")
    version_tuple(value)
    return value


@dataclass(frozen=True)
class Release:
    commit: str
    version: str

    def __post_init__(self):
        if not isinstance(self.commit, str) or not SHA.fullmatch(self.commit):
            raise ValueError("Неверный идентификатор коммита")
        version_tuple(self.version)


def git(directory, *args, timeout=25):
    # No inherited Git config, helpers, repository, environment credentials or arbitrary URL.
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/nonexistent",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "https",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "LC_ALL": "C",
    }
    for key in ("HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy", "SSL_CERT_FILE"):
        if key in os.environ:
            env[key] = os.environ[key]
    try:
        return subprocess.run(
            [
                "/usr/bin/git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "http.followRedirects=false",
                "-c",
                "fetch.fsckObjects=true",
                "-c",
                "transfer.fsckObjects=true",
                *args,
            ],
            cwd=directory,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=timeout,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise ReleaseError("GitHub недоступен или проверка Git не пройдена.") from None


def main_ref(directory):
    raw = git(directory, "ls-remote", "--refs", "--exit-code", REPOSITORY, REF, timeout=12)
    match = re.fullmatch(rb"([0-9a-f]{40})\trefs/heads/main\n?", raw)
    if not match:
        raise ReleaseError("Не удалось проверить ссылку main.")
    return match[1].decode("ascii")


def fetch_release(directory, expected=None, *, checkout=False):
    """Use a new private repository each time, never an old remote-tracking ref or CDN response."""
    commit = main_ref(directory)
    if expected is not None and commit != expected.commit:
        raise ReleaseError("Ветка main изменилась. Проверьте версию снова.")
    git(directory, "init", "-q", "--template=")
    git(directory, "fetch", "--quiet", "--depth=1", "--no-tags", "--no-recurse-submodules", REPOSITORY, REF)
    if git(directory, "rev-parse", "--verify", "FETCH_HEAD^{commit}").strip() != commit.encode():
        raise ReleaseError("Ветка main изменилась во время проверки.")
    version = parse_version(git(directory, "show", f"{commit}:pilot/__init__.py"))
    found = Release(commit, version)
    if expected is not None and expected != found:
        raise ReleaseError("Коммит или версия не совпадает с подтверждением.")
    if checkout:
        git(directory, "fsck", "--strict", "--no-dangling")
        git(directory, "checkout", "--quiet", "--detach", commit)
        if main_ref(directory) != commit:
            raise ReleaseError("Во время загрузки вышло новое обновление. Проверьте версию повторно.")
    return found


def latest_release():
    with tempfile.TemporaryDirectory(prefix="pilot-check-") as directory:
        return fetch_release(Path(directory))
