"""Fixed-repository version check. Never execute downloaded code."""
import re
from urllib.request import Request, build_opener
from .telegram import NoRedirect
from . import __version__

SOURCE = "https://raw.githubusercontent.com/wseinsshop-alt/-FunPay-Pilot/main/pilot/__init__.py"


def version_tuple(value):
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:-dev\.(\d+))?", value)
    if not match:
        raise ValueError("Неизвестный формат версии.")
    major, minor, patch = (int(match[i]) for i in (1, 2, 3))
    return major, minor, patch, int(match[4] is None), int(match[4] or 0)


def check():
    try:
        req = Request(SOURCE, headers={"User-Agent": "FunPay-Pilot"})
        with build_opener(NoRedirect()).open(req, timeout=8) as response:
            data = response.read(4097)
        if len(data) > 4096:
            raise ValueError
        text = data.decode("utf-8")
        match = re.search(r"^__version__\s*=\s*['\"]([^'\"]+)['\"]\s*$", text, re.M)
        if not match:
            raise ValueError
        latest = match[1]
        newer = version_tuple(latest) > version_tuple(__version__)
        return {"latest": latest, "newer": newer}
    except (OSError, ValueError, UnicodeError):
        return {"error": "Не удалось проверить версию."}
