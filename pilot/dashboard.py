"""OrdersDashboard routines adapted for Pilot. MIT, © 2026 yungspiderq.

See docs/THIRD_PARTY_NOTICES.txt. Reminders use only the verified order ID.
"""


def human_delta(seconds: float) -> str:
    """«2 дн. 5 ч.», «5 ч. 23 мин.», «23 мин.», «45 сек.»"""
    seconds = int(max(0, seconds))
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if d:
        return f"{d} дн. {h} ч."
    if h:
        return f"{h} ч. {m} мин."
    if m:
        return f"{m} мин."
    return f"{s} сек."


def fill_template(template, order_id):
    return template.replace("$order", order_id).replace("{order_id}", order_id)
