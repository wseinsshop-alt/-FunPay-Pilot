"""ReplyKeyboard views for the integrated plugins. No inventory values leave the vault."""

from datetime import datetime
from html import escape

from .dashboard import human_delta
from .plugins import DEFAULTS, INTERVALS, PLUGINS
from .settings import MSK

ENABLE, DISABLE = "🟢 Включить", "🔴 Выключить"
INTERVAL, LIMIT, TEMPLATE = "⏱ Интервал", "🔢 Лимит повторов", "📝 Шаблон"
THRESHOLD, BALANCE_LOT = "💰 Порог", "🔎 Лот для баланса"
WAREHOUSES, ADD_DEPOT = "🏬 Склады", "➕ Создать склад"
UPLOAD, RENAME, DELETE = "📥 Загрузить TXT", "✏️ Переименовать", "🗑 Удалить склад"
BIND, UNBIND = "🔗 Привязать лот", "⛓ Отвязать лот"
HISTORY, RESOLVE = "🗂 История", "🔍 Сверить выдачу"
DELIVERED, RETIRE = "✅ Выдано вручную", "⛔ Списать резерв"
PREVIOUS, NEXT = "⬅️ Ранее", "Далее ➡️"
STARS = {f"{i} ⭐": f"review:{i}" for i in range(1, 6)}
PAGE_SIZE = 6
STATES = {
    "sending": "отправка",
    "done": "подтверждено",
    "retired": "списано",
    "unknown": "нужна сверка",
    "limited": "ожидание площадки",
    "rejected": "отклонено",
}
DESCRIPTIONS = {
    "raise": "Только собственные активные лоты. Срок ожидания площадки имеет приоритет. Во сне поднятие приостанавливается.",
    "review": "Ответ по оценке на новый отзыв покупателя. Уже опубликованные ответы сохраняются.",
    "reminder": "Пишет покупателю в чат заказа после подтверждённой выдачи. При споре, отмене или завершении отправка блокируется.",
    "support": "Обращение в поддержку по выданному и оплаченному заказу. Не более одного на заказ и одного в сутки.",
    "payout": "Оповещение при достижении порога доступной суммы. Реквизиты и переводы не используются.",
    "delivery": "Новые оплаченные заказы с проверенным лотом, покупателем и количеством. Неясная отправка останавливает повторную выдачу.",
}


def plugin(page, opts):
    from .ui import BACK, nav, no, yes

    cfg = {**DEFAULTS, **opts.get("config", {})}
    enabled = opts.get("enabled", {}).get(page)
    active = page in opts.get("active", set())
    reason = opts.get("reasons", {}).get(page)
    status = "🟢 Работает" if active else "🟠 Приостановлен" if enabled else "🔴 Выключен"
    if opts.get("sleep") and enabled and page == "raise":
        status = "🌙 На паузе"
    lines = [f"<b>{PLUGINS[page][0]}</b>", DESCRIPTIONS[page], "", status]
    rows = []
    if reason:
        lines.append("⚠️ " + escape(reason))
    if enabled or not reason:
        rows.append([no(DISABLE) if enabled else yes(ENABLE)])
    if page in INTERVALS:
        lines.append(f"Интервал · {human_delta(cfg[page + '_interval'] * 60)}")
        rows.append([nav(INTERVAL)])
    if page == "reminder":
        lines.append(f"Сообщений на заказ · до {cfg['reminder_limit']}")
        if cfg.get("reminder_template"):
            lines.append("Шаблон · " + escape(cfg["reminder_template"][:250]))
        rows[-1].append(nav(LIMIT))
        rows.append([nav(TEMPLATE)])
    if page in {"support", "reminder"}:
        rows.append([nav(DELIVERED)])
    if page == "payout":
        t = cfg.get("payout_threshold") or {}
        if t.get("amount"):
            lines.append(f"Порог · {escape(str(t['amount']))} {escape(str(t['currency']))}")
        if cfg.get("balance_lot"):
            lines.append("Лот · #" + escape(str(cfg["balance_lot"])))
        rows.append([nav(THRESHOLD), nav(BALANCE_LOT)])
    if page == "review":
        lines.append("")
        for text, field in STARS.items():
            entry = cfg.get(field) or ""
            lines.append(
                text
                + " · "
                + (escape(entry[:90]) + ("…" if len(entry) > 90 else "") if entry else "без ответа")
            )
        rows.extend([[nav(k) for k in list(STARS)[:3]], [nav(k) for k in list(STARS)[3:]]])
    if page == "delivery":
        depots = opts.get("warehouses", [])
        lines.append(f"Складов · {len(depots)}   Остаток · {sum(d['available'] for d in depots)}")
        rows.append([nav(WAREHOUSES), nav(RESOLVE)])
    lines.append("Подтверждённых операций · " + str(opts.get("counters", {}).get(page, 0)))
    rows.append([nav(HISTORY), nav(BACK)])
    return "\n".join(lines), rows


def pager(offset, more):
    from .ui import nav

    result = []
    if offset:
        result.append(nav(PREVIOUS))
    if more:
        result.append(nav(NEXT))
    return [result] if result else []


def warehouse(opts):
    from .ui import BACK, nav, no, yes

    depots = opts.get("warehouses", [])
    bindings = opts.get("bindings", {})
    offset = opts.get("offset", 0)
    lines = [f"<b>{WAREHOUSES}</b> · {len(depots)}"]
    for entry in depots[offset : offset + PAGE_SIZE]:
        ids = [lot for lot, w in bindings.items() if w == entry["id"]]
        lots = ", ".join(ids[:8]) + ("…" if len(ids) > 8 else "")
        lines.extend(
            [
                "",
                f"<b>№{entry['id']} · {escape(entry['name'])}</b>",
                f"Остаток {entry['available']} · резерв {entry['reserved']} · выдано {entry['delivered']}",
            ]
        )
        if lots:
            lines.append("Лоты · " + escape(lots))
    if not depots:
        lines.append("Создайте склад, загрузите товары из TXT и привяжите ID лота.")
    rows = pager(offset, len(depots) > offset + PAGE_SIZE)
    rows.append([yes(ADD_DEPOT)])
    if depots:
        rows.extend([[nav(UPLOAD), nav(RENAME)], [nav(BIND), nav(UNBIND)], [no(DELETE)]])
    return "\n".join(lines), rows + [[nav(BACK)]]


def history(opts):
    from .ui import BACK, nav

    plugin = opts["history_plugin"]
    entries = opts.get("history", [])
    offset = opts.get("offset", 0)
    lines = [f"<b>{PLUGINS[plugin][0]}</b> · история"]
    if not entries:
        lines.append("Операций пока нет.")
    for row in entries[:PAGE_SIZE]:
        stamp = datetime.fromtimestamp(row["updated"], MSK).strftime("%d.%m %H:%M")
        ref = escape(row["subject"])
        lines.append(f"\n{stamp} МСК · #{ref} · {STATES[row['state']]}")
        if plugin == "delivery" and row["lot"]:
            lines.append(f"Лот #{escape(row['lot'])} · {row['qty']} шт.")
        if plugin == "support" and row["ref"]:
            number = escape(row["ref"])
            lines.append(
                f"Обращение №{number} · " + escape(opts.get("tickets", {}).get(row["subject"], "открыто"))
            )
        if plugin == "reminder":
            lines.append(f"Попытка №{row['seq']}")
    return "\n".join(lines), pager(offset, len(entries) > PAGE_SIZE) + [[nav(BACK)]]
