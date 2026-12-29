"""No write operations: authorized account reads only."""
import os
import re
import time
from .funpay import FunPayClient, AccessDenied, TemporaryError, PilotError, order_counts
def allowed():
    return os.environ.get("PILOT_READ_ALLOWED") == "1"
def normalize(key):
    key=key.strip()
    if key.startswith("golden_key="):
        key=key.removeprefix("golden_key=").removesuffix(";").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}",key):
        raise ValueError("Неверный формат ключа.")
    return key
def fetch(key):
    if not allowed():
        raise PermissionError("Чтение аккаунта не разрешено.")
    client=FunPayClient(normalize(key),"FunPay-Pilot")
    profile=client.profile()
    if type(profile.get("id")) is not int or profile["id"]<=0 or not profile.get("username"):
        raise PilotError("Профиль не подтверждён.")
    snap={"id":profile["id"],"account":profile["username"],"observed_at":int(time.time())}
    if profile.get("balance"): snap["balance"]=profile["balance"]
    for operation in ("details","rating","orders"):
        try:
            result=getattr(client,operation)()
            if operation=="details":
                for k in ("balance","available","currency","rating"):
                    if result.get(k) is not None and result.get(k)!="":
                        snap[k]=result[k]
            elif operation=="rating" and result:
                snap["rating"]=result
            elif operation=="orders" and result:
                snap.update(order_counts(result))
                snap["scope"]="page"
        except (AccessDenied,TemporaryError):
            raise
        except PilotError:
            # One missing optional field must not suppress the other reads.
            continue
    return snap
