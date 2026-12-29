"""Version check and request for the fixed, locally installed update service."""
import os
import re
from pathlib import Path
from urllib.request import Request, urlopen
from . import __version__

VERSION_URL = "https://raw.githubusercontent.com/wseinsshop-alt/-FunPay-Pilot/main/pilot/__init__.py"
STATUS = Path("/opt/funpay-pilot/update-status")

def version_tuple(value):
    if not re.fullmatch(r"\d{1,6}\.\d{1,6}\.\d{1,6}", value):
        raise ValueError("Invalid version")
    return tuple(map(int, value.split(".")))

def latest_version():
    with urlopen(Request(VERSION_URL, headers={'Cache-Control': 'no-cache', 'User-Agent': 'FunPay-Pilot'}), timeout=10) as response:
        body = response.read(4096).decode("utf-8")
    match = re.search(r"__version__\s*=\s*['\"](\d+\.\d+\.\d+)['\"]", body)
    if not match:
        raise ValueError("Version not found")
    version = match.group(1)
    version_tuple(version)
    return version

def update_available(version):
    return version_tuple(version) > version_tuple(__version__)

def status():
    try:
        return STATUS.read_text(encoding="utf-8")[:300]
    except OSError:
        return "Обновление ещё не запускалось."

def request_update():
    root = Path(os.environ.get("PILOT_DATA", "./data"))
    path = root / "update.request"
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        return False
    os.close(fd)
    return True
