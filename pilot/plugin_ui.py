"""ReplyKeyboard views for the integrated plugins. No inventory values leave the vault."""

import time
from datetime import datetime
from html import escape

from .dashboard import human_delta
from .plugins import DEFAULTS, INTERVALS, PLUGINS
from .settings import MSK
from .support import LABELS, TICKET

ENABLE, DISABLE = "🟢 Включить", "🔴 Выключить"
INTERVAL, LIMIT, TEMPLATE = "⏱ Интервал", "🔢 Лимит повторов", "📝 Шаблон"
THRESHOLD, BALANCE_LOT = "💰 Порог", "🔎 Лот для баланса"
WAREHOUSES, ADD_DEPOT = "🏬 Склады", "➕ Создать склад"
UPLOAD, RENAME, DELETE = "📥 Загрузить TXT", "✏️ Переименовать", "🗑 Удалить склад"
BIND, UNBIND = "🔗 Привязать лот", "⛓ Отвязать лот"
HISTORY, RESOLVE = "🗂 История", "🔍 Сверить выдачу"
TICKET_CHECK = "🔄 Статус №"
DELIVERED, RETIRE = "✅ Выдано вручную", "⛔ Списать резерв"
PREVIOUS, NEXT = "⬅️ Ранее", "Далее ➡️"
CHECK, STOP_ALL = "🔍 Проверить", "⏹ Выключить плагины"
MY_LOTS = "📋 Мои лоты"
CHECK_RAISE, CHECK_SLEEP = "🔍 Сверить поднятие", "🔍 Сверить лот"
PREVIEW = "👁 Пример"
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
    "online": "Поддерживает сеанс FunPay раз в минуту, пока бот запущен. Работает и в спящем режиме.",
    "raise": "Только собственные активные лоты. Срок ожидания площадки имеет приоритет. Во сне поднятие приостанавливается.",
    "review": "Ответ по оценке на новый отзыв покупателя. Уже опубликованные ответы сохраняются.",
    "reminder": "Пишет покупателю в чат заказа после подтверждённой выдачи. При споре, отмене или завершении отправка блокируется.",
    "support": "Пишет в поддержку, если выданный заказ остаётся открытым. Одно обращение на заказ, не более одного в сутки.",
    "payout": "Уведомляет один раз при достижении порога. Вывод подтверждаете самостоятельно в разделе «Финансы» на FunPay.",
    "delivery": "Новые оплаченные заказы с проверенным лотом, покупателем и количеством. Неясная отправка останавливает повторную выдачу.",
}


def indicator(page, opts):
    if page in opts.get("active", set()):
        return "🟢 Работает"
    if opts.get("enabled", {}).get(page):
        if page == "online" and not opts.get("reasons", {}).get(page):
            return "🕒 Включён · ожидание ответа"
        return "🌙 На паузе" if page == "raise" and opts.get("sleep") else "🟠 На паузе"
    return "🔴 Выключен"


def plugin(page, opts):
    from .ui import BACK, nav, no, yes

    cfg = {**DEFAULTS, **opts.get("config", {})}
    enabled = opts.get("enabled", {}).get(page)
    reason = opts.get("reasons", {}).get(page)
    lines = [f"<b>{PLUGINS[page][0]}</b>", "└ " + indicator(page, opts), "", DESCRIPTIONS[page]]
    rows = [[no(DISABLE) if enabled else yes(ENABLE)]]
    if reason:
        rows[0].append(nav(CHECK))
    if reason:
        lines.append("\n⚠️ " + escape(reason))
    lines.append("")
    if page != "online":
        lines.append("<b>Настройки</b>")
    if page in INTERVALS:
        lines.append(f"Интервал · {human_delta(cfg[page + '_interval'] * 60)}")
        rows.append([nav(INTERVAL)])
    if page == "raise":
        listed = opts.get("listed", {})
        lines.append(f"Активных лотов · {len(listed)}   Разделов · {len(set(listed.values()))}")
        seconds = opts.get("raise_due", 0) - time.time()
        if enabled and seconds > 0:
            lines.append("Следующее поднятие не раньше чем через " + human_delta(seconds))
        rows[-1].append(nav(MY_LOTS))
        if issues := opts.get("unknown_raise"):
            lines.append(f"Нужна сверка разделов · {len(issues)}")
            rows.append([nav(CHECK_RAISE)])
    if page == "reminder":
        lines.append(f"Сообщений на заказ · до {cfg['reminder_limit']}")
        if cfg.get("reminder_template"):
            lines.append("Шаблон · " + escape(cfg["reminder_template"][:250]))
        rows[-1].append(nav(LIMIT))
    if page == "support":
        lines.append("Дополнение · " + escape((cfg.get("support_template") or "без дополнения")[:180]))
    if page in {"support", "reminder"}:
        rows.append([nav(TEMPLATE), nav(PREVIEW)])
        rows[-1].append(nav(DELIVERED))
    if page == "payout":
        t = cfg.get("payout_threshold") or {}
        if t.get("amount"):
            lines.append(f"Порог · {escape(str(t['amount']))} {escape(str(t['currency']))}")
        balances = opts.get("balances") or {}
        for code in ("RUB", "USD", "EUR"):
            if code in balances:
                lines.append(f"Доступно · {escape(str(balances[code]))} {code}")
        if cfg.get("balance_lot"):
            lines.append("Лот · #" + escape(str(cfg["balance_lot"])))
        lines.append('<a href="https://funpay.com/account/balance">Открыть финансы FunPay</a>')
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
        rows.extend([[nav(k) for k in list(STARS)[:3]], [nav(k) for k in list(STARS)[3:]] + [nav(PREVIEW)]])
    if page == "delivery":
        depots = opts.get("warehouses", [])
        lines.append(f"Складов · {len(depots)}   Остаток · {sum(d['available'] for d in depots)}")
        lines.append(f"Привязано лотов · {len(opts.get('bindings', {}))}")
        rows.append([nav(WAREHOUSES), nav(MY_LOTS)])
        if depots or enabled:
            rows.append([nav(RESOLVE)])
    if page == "online":
        if type(opts.get("profile_online")) is bool:
            lines.append("Статус в профиле · " + ("онлайн" if opts["profile_online"] else "офлайн"))
        if last := opts.get("online_last"):
            lines.append(
                "Последняя связь · " + datetime.fromtimestamp(last, MSK).strftime("%d.%m %H:%M:%S МСК")
            )
        elif enabled:
            lines.append("Ожидаю первый ответ FunPay.")
        return "\n".join(lines), rows + [[nav(BACK)]]
    count = opts.get("counters", {}).get(page, 0)
    if count:
        lines.append(f"Подтверждённых операций · {count}")
    start = lines.index("<b>Настройки</b>") + 1
    details = [line for line in lines[start:] if line]
    lines[start:] = [("└ " if i == len(details) - 1 else "├ ") + line for i, line in enumerate(details)]
    if not details:
        lines.pop()
    rows.append(
        ([nav(HISTORY)] if enabled or count or reason or page in {"delivery", "support", "raise"} else [])
        + [nav(BACK)]
    )
    return "\n".join(lines), rows


def pager(offset, more):
    from .ui import nav

    result = []
    if offset:
        result.append(nav(PREVIOUS))
    if more:
        result.append(nav(NEXT))
    return [result] if result else []


def listed_lots(opts):
    from .ui import BACK, nav, visibility_text

    entries = sorted(opts.get("listed", {}).items(), key=lambda pair: (pair[1], pair[0]))
    offset = opts.get("offset", 0)
    lines = [f"<b>{MY_LOTS}</b> · {len(entries)}", "Предложения из профиля FunPay."]
    if opts.get("showcase") and (opts.get("sleep") or opts.get("pending_lots")):
        lines.append(visibility_text(opts, opts.get("sleep")))
    for lot, section in entries[offset : offset + PAGE_SIZE]:
        depot = opts.get("bindings", {}).get(lot)
        label = f"склад №{depot}" if depot else "без склада"
        lines.append(f'\n<a href="https://funpay.com/lots/offer?id={lot}">#{lot}</a> · {label}')
        name = opts.get("section_names", {}).get(section)
        lines.append(f"Раздел #{section}" + (" · " + escape(name) if name else ""))
    if not entries:
        lines.append("Пока нет подтверждённых лотов. Проверьте подключение и активность предложений.")
    rows = pager(offset, len(entries) > offset + PAGE_SIZE)
    return "\n".join(lines), rows + [[nav(BACK)]]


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
    enabled = opts.get("enabled", {}).get("delivery")
    lines.insert(1, "Автовыдача · " + indicator("delivery", opts))
    if reason := opts.get("reasons", {}).get("delivery"):
        lines.insert(2, "⚠️ " + escape(reason))
    rows.insert(0, [no(DISABLE) if enabled else yes(ENABLE), nav(CHECK)])
    rows.append([yes(ADD_DEPOT)])
    if depots:
        rows.extend([[nav(UPLOAD), nav(RENAME)], [nav(BIND), nav(UNBIND)], [nav(MY_LOTS), no(DELETE)]])
    return "\n".join(lines), rows + [[nav(BACK)]]


def history(opts):
    from .ui import BACK, nav

    plugin = opts["history_plugin"]
    entries = opts.get("history", [])
    offset = opts.get("offset", 0)
    lines = [f"<b>{PLUGINS[plugin][0]}</b> · история"]
    checks = []
    if not entries:
        lines.append("Операций пока нет.")
    for row in entries[:PAGE_SIZE]:
        stamp = datetime.fromtimestamp(row["updated"], MSK).strftime("%d.%m %H:%M")
        ref = escape(row["subject"])
        state = STATES[row["state"]]
        if plugin == "raise" and row["state"] == "retired":
            state = "сверено вручную"
        lines.append(f"\n{stamp} МСК · #{ref} · {state}")
        if plugin == "delivery" and row["lot"]:
            lines.append(f"Лот #{escape(row['lot'])} · {row['qty']} шт.")
        if plugin == "support" and row["ref"]:
            number = escape(row["ref"])
            state = opts.get("tickets", {}).get(row["subject"], "open")
            state = LABELS.get(state, "статус не подтверждён")
            if TICKET.fullmatch(number):
                lines.append(
                    f'<a href="https://support.funpay.com/tickets/{number}">Обращение №{number}</a> · '
                    + state
                )
                checks.append(nav(TICKET_CHECK + number))
                if stamp := opts.get("ticket_times", {}).get(row["subject"]):
                    lines.append("Сверено " + datetime.fromtimestamp(stamp, MSK).strftime("%d.%m %H:%M МСК"))
        if plugin == "raise" and row["ref"] and str(row["ref"]).isdigit():
            due = int(row["ref"])
            if 0 < due < 253402210800:
                lines.append("Пауза до " + datetime.fromtimestamp(due, MSK).strftime("%d.%m %H:%M МСК"))
        if plugin == "reminder":
            lines.append(f"Попытка №{row['seq']}")
    rows = [checks[i : i + 2] for i in range(0, len(checks), 2)]
    return "\n".join(lines), rows + pager(offset, len(entries) > PAGE_SIZE) + [[nav(BACK)]]
