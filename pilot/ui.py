"""Compact Telegram menus with HTML-escaped values and typed ReplyKeyboard buttons."""

from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from . import __version__, branding
from . import plugin_ui as pu
from . import settings as cfg
from .plugins import PLUGINS

SEP = "━━━━━━━━━━━━━━━━━━"
MENU, SETTINGS = "🧩 Плагины", "⚙️ Настройки"
REFRESH = "🔄 Обновить"
ACCOUNT, SALES = "👤 Аккаунт", "🛍 Продажи"
GOLD, BRAND = "🔑 Golden Key", "🎨 Оформление"
UPDATE, NOTIFY = "🔄 Обновление", "🔔 Уведомления"
SLEEP, RESET = "🌙 Спящий режим", "🗑 Сброс"
BACK, CANCEL = "◀️ Назад", "❌ Отмена"
ADD, REPLACE = "➕ Добавить ключ", "🔑 Заменить ключ"
DISCONNECT = "🚫 Отключить ключ"
CONFIRM = "✅ Подтвердить"
CHECK_KEY = "🔍 Проверить подключение"
LINKS = {
    MENU: "plugins",
    SETTINGS: "settings",
    ACCOUNT: "account",
    SALES: "sales",
    GOLD: "gold",
    BRAND: "branding",
    UPDATE: "update",
    NOTIFY: "notices",
    SLEEP: "sleep",
    RESET: "reset",
    **{v[0]: k for k, v in PLUGINS.items()},
}
PARENTS = {
    "plugins": "home",
    "settings": "home",
    "account": "plugins",
    "sales": "plugins",
    "gold": "settings",
    "branding": "settings",
    "update": "settings",
    "notices": "settings",
    "sleep": "settings",
    "reset": "settings",
    "schedule": "sleep",
    "warehouses": "delivery",
    **{k: v[1] for k, v in PLUGINS.items()},
}


def nav(t):
    return (t, "primary")


def yes(t):
    return (t, "success")


def no(t):
    return (t, "danger")


def values(rows):
    return {i if isinstance(i, str) else i[0] for row in rows for i in row}


def show_value(value):
    return "(нет данных)" if value is None or value == "" else escape(str(value)[:100])


def money_text(snap, field, fallback):
    amounts = snap.get(field)
    if isinstance(amounts, dict):
        parts = [
            show_value(amounts[c]) + " " + symbol
            for c, symbol in (("RUB", "₽"), ("USD", "$"), ("EUR", "€"))
            if c in amounts and amounts[c] is not None and amounts[c] != ""
        ]
        if parts:
            return ", ".join(parts)
    return show_value(snap.get(fallback))


def present(value):
    return value is not None and value != "" and not isinstance(value, bool)


def section(title, rows):
    rows = [(label, value) for label, value in rows if present(value)]
    if not rows:
        return ""
    return (
        title
        + "\n"
        + "\n".join(
            ("└ " if i == len(rows) - 1 else "├ ") + label + ": " + str(value)
            for i, (label, value) in enumerate(rows)
        )
    )


def optional_money(snap, field, fallback):
    result = money_text(snap, field, fallback)
    return None if result == "(нет данных)" else result


def connection_success(snap):
    return "✅ Аккаунт FunPay успешно подключён!"


def visibility_text(options, sleeping):
    status = options.get("visibility", "restored")
    checked = options.get("visibility_check")
    if status == "unknown":
        return "⚠️ Видимость не подтверждена. Проверьте витрину на FunPay и после выхода из сна нажмите «Сверить лот»."
    if problem := options.get("sleep_problem"):
        return "⚠️ " + problem
    if options.get("sleep_limited") and (sleeping or status == "disabled"):
        return "⏳ FunPay ограничил запросы. Проверка витрины отложена."
    if status == "manual":
        return "Видимость изменена вручную. Pilot не будет переключать витрину."
    if status in {"disabling", "restoring"}:
        return "⏳ Проверяю результат на FunPay."
    if status == "disabled":
        if checked and not checked["hidden"]:
            return "⚠️ Витрина открыта вручную."
        return "✅ Все предложения скрыты ботом." if sleeping else "⏳ Ожидается восстановление витрины."
    if sleeping:
        return "⏳ Скрытие пока не подтверждено."
    return "После сна Pilot откроет витрину, только если сам её скрыл."


def source_report(snap):
    """Report observed capabilities, without exposing session or order data."""
    facts = (snap.get("_facts") or {}).values()
    sources = (
        ("Продажи", snap.get("scope") in {"sales", "page"}),
        ("Лента заказов", snap.get("_feed_ready")),
        ("Детали заказов", bool(snap.get("_facts"))),
        ("Сведения о спорах", any(type(row.get("disputed")) is bool for row in facts)),
        ("Отзывы", "review_count" in snap or any("review" in row for row in facts)),
        ("Чаты", "_chats" in snap),
        ("Лоты", "_lots" in snap),
        ("Каталог", bool(snap.get("_section_names"))),
        ("Баланс", bool(snap.get("balances")) or present(snap.get("balance"))),
        ("Доступно к выводу", bool(snap.get("available_balances")) or present(snap.get("available"))),
    )
    lines = ["<b>Проверка данных FunPay</b>"]
    if snap.get("id"):
        lines.append("├ Профиль · " + show_value(snap["id"]))
    if "_session_ready" in snap:
        lines.append("└ Сеанс сайта · " + ("подтверждён" if snap["_session_ready"] else "нет токена формы"))
    for symbol, available in (("✅ Получены", True), ("⚪ Не подтверждены", False)):
        names = [name for name, result in sources if bool(result) == available]
        if names:
            lines.append(symbol + " · " + ", ".join(names))
    if snap.get("_feed_gap"):
        lines.append("⚠️ Лента прерывалась. Проверьте заказы за пропущенное время.")
    if snap.get("_blocked_sources"):
        lines.append("Часть запросов приостановлена. После восстановления доступа повторите проверку.")
    return "\n".join(lines)


def statistics_section(snap, key, title):
    group = snap.get("sales_stats", {}).get(key, {})
    rows = []
    for period, label in (
        ("day", "За 24 часа"),
        ("week", "За 7 дней"),
        ("month", "За 30 дней"),
        ("page", "Учтено"),
    ):
        item = group.get(period, {})
        if type(item.get("count")) is not int:
            continue
        count = str(item["count"])
        amounts = optional_money(item, "amounts", "amount")
        if amounts is not None:
            count += " · " + amounts
        rows.append((label, count))
    return section(title, rows)


def render(page, snap=None, *, connected=False, configured=False, read_allowed=False, options=None):
    snap = snap or {}
    options = options or {}
    sleep = options.get("sleep", False)
    sleep_status = "🟢 Включён" if sleep else "🔴 Выключен"
    tail = [[nav(BACK)]]
    status = "🟢 Активен" if connected else "🔴 Неактивен"
    active = options.get("active", set())
    if page == "home":
        lines = ["<b>✈️ FunPay • Pilot</b>"]
        if snap.get("account"):
            lines.append("├ 👤 Аккаунт: " + show_value(snap["account"]))
            if present(snap.get("id")):
                lines[-1] += "\n└ 🆔 ID: " + show_value(snap["id"])
        else:
            lines.append("Для начала откройте «Настройки» → «Golden Key».")
        finance = section(
            "<b>💳 Финансы</b>",
            [
                ("Баланс", optional_money(snap, "balances", "balance")),
                ("В сделках", optional_money(snap, "deal_balances", "in_deals")),
                ("Доступно к выводу", optional_money(snap, "available_balances", "available")),
                ("Валюта", show_value(snap["currency"]) if present(snap.get("currency")) else None),
            ],
        )
        orders = section(
            "<b>📦 Заказы</b>",
            [
                (label, show_value(snap[key]) if type(snap.get(key)) is int else None)
                for key, label in (
                    ("active", "Активные"),
                    ("completed", "Завершённые"),
                    ("cancelled", "Отменённые"),
                    ("unknown", "Прочие"),
                )
                if key != "unknown" or (snap.get("unknown") or 0) > 0
            ],
        )
        if orders and snap.get("scope") == "page":
            total = snap.get("total")
            orders += "\nОхват статистики · недавние заказы" + (f" ({total})" if type(total) is int else "")
        lines.extend(
            filter(
                bool,
                (
                    finance,
                    orders,
                    statistics_section(snap, "completed", "<b>📈 Продажи</b>"),
                    statistics_section(snap, "cancelled", "<b>↩️ Возвраты</b>"),
                ),
            )
        )
        system = (
            "<b>🔌 Система</b>\n├ FunPay: "
            + status
            + "\n├ VPS: 🟢 Активен\n└ Активные плагины: "
            + str(len(active))
        )
        if sleep or options.get("pending_lots"):
            system += "\n🌙 " + ("Спящий режим включён" if sleep else "Сверка после сна")
            if options.get("showcase"):
                system += "\n" + visibility_text(options, sleep)
        if type(snap.get("observed_at")) in (int, float):
            stamp = datetime.fromtimestamp(snap["observed_at"], ZoneInfo("Europe/Moscow")).strftime(
                "%d.%m.%Y %H:%M:%S МСК"
            )
            system += "\n🕒 " + ("Обновлено: " if connected else "Последние данные: ") + stamp
        lines.append(system)
        return "\n\n".join(lines), [[MENU, SETTINGS], [nav(REFRESH)]]
    if page == "settings":
        return (
            f"<b>{SETTINGS} · Pilot {__version__}</b>\n\n<b>Подключение</b>\n├ FunPay · {status}\n└ Спящий режим: {sleep_status}\n\n<b>Управление</b>\n├ Golden Key · доступ к магазину\n├ Оформление · имя, описание и фото\n└ Уведомления · события для вас",
            [[nav(GOLD), nav(BRAND)], [nav(UPDATE), nav(NOTIFY)], [nav(SLEEP), no(RESET)], *tail],
        )
    if page in {"plugins", "account", "sales"}:
        title = {"plugins": MENU, "account": ACCOUNT, "sales": SALES}[page]
        names = {p: name for p, (name, g) in PLUGINS.items() if page == "plugins" or g == page}
        text = f"<b>{title}</b>\nАктивных плагинов: {len(set(names) & active)} из {len(names)}"
        for group, heading in (("account", ACCOUNT), ("sales", SALES)):
            items = [p for p in names if PLUGINS[p][1] == group]
            if not items:
                continue
            if page == "plugins":
                text += f"\n\n<b>{heading}</b>"
            for p in items:
                branch = "└" if p == items[-1] else "├"
                text += f"\n{branch} {names[p]} · {pu.indicator(p, options)}"
        paused = [p for p in names if options.get("enabled", {}).get(p) and options.get("reasons", {}).get(p)]
        if paused:
            text += "\n\n<b>Что мешает работе</b>"
            for p in paused:
                text += f"\n└ {names[p]} · " + escape(options["reasons"][p])
        if page == "sales":
            warehouses = options.get("warehouses", [])
            text += f"\nСкладов: {len(warehouses)} · лотов: {len(options.get('bindings', {}))}"
            text += f"\nТоваров в наличии: {sum(d['available'] for d in warehouses)}"
        if page == "plugins":
            if not configured:
                text += "\n\n🔑 Сначала подключите Golden Key в настройках."
            actions = [nav(pu.CHECK)]
            if any(options.get("enabled", {}).values()):
                actions.append(no(pu.STOP_ALL))
            return text, [[nav(ACCOUNT), nav(SALES)], actions, *tail]
        buttons = []
        for p, name in names.items():
            button = yes if p in active else nav
            if not buttons or len(buttons[-1]) == 2:
                buttons.append([])
            buttons[-1].append(button(name))
        if page == "account":
            text += f"\n{SLEEP}  ·  {sleep_status}"
            buttons.append([yes(SLEEP) if sleep else nav(SLEEP)])
        return text, buttons + tail
    if page in PLUGINS:
        return pu.plugin(page, options)
    if page == "listed":
        return pu.listed_lots(options)
    if page == "warehouses":
        return pu.warehouse(options)
    if page == "history":
        return pu.history(options)
    if page == "gold":
        rows = []
        if configured and read_allowed:
            rows.append([nav(CHECK_KEY)])
        if read_allowed and options.get("chat_input", True):
            rows.append([yes(REPLACE if configured else ADD)])
        if configured:
            rows.append([no(DISCONNECT)])
        note = "Новый ключ заменит сохранённый только после проверки."
        if not read_allowed:
            note = "Чтение аккаунта отключено на сервере. Не присылайте ключ."
        elif not options.get("chat_input", True):
            note = "Ввод через Telegram отключён на сервере."
        lines = [f"<b>{GOLD}</b>", "Ключ сохранён." if configured else "Ключ не добавлен.", note]
        if configured and read_allowed:
            if connected:
                lines.extend(["", source_report(snap)])
            else:
                lines.append("⚠️ Соединение с FunPay не подтверждено.")
        return "\n".join(lines), rows + tail
    if page == "branding":
        if not connected or not snap.get("account"):
            return f"<b>{BRAND}</b>\nДля применения оформления подключите FunPay.", [[nav(GOLD), nav(BACK)]]
        has_photo = options.get("has_photo", False)
        rows = [[yes(cfg.APPLY), no(CANCEL)]]
        if not has_photo and options.get("can_upload"):
            rows.insert(0, [nav(branding.UPLOAD)])
        photo = (
            "Аватарка готова к установке."
            if has_photo
            else "Файл аватарки недоступен. Текущее фото сохранится."
        )
        return (
            f"<b>{BRAND}</b>\n{photo}\n\n<b>{branding.NAME}</b>\n"
            + escape(branding.description(snap["account"])),
            rows,
        )
    if page == "notices":
        prefs = options.get("notices", {})
        lines = []
        for entry in options.get("notice_status", []):
            state = "Повтор отложен" if entry["retry_at"] else "Доставка не подтверждена"
            code = f" · HTTP {entry['code']}" if entry["code"] else ""
            lines.append(f"⚠️ {state}{code} · {escape(entry['text'][:110])}")
        if not connected:
            lines.append("⚠️ Нет связи с FunPay. Проверьте Golden Key.")
        else:
            lines.append("Проверка каждые 2 мин · только новые события")
        buttons = []
        missing = set()
        if not connected:
            missing.update(
                (
                    "new_order",
                    "closed_order",
                    "cancelled_order",
                    "message",
                    "rating",
                    "balance",
                    "available",
                    "review",
                    "dispute",
                )
            )
        if "_orders" not in snap:
            missing.update(("new_order", "closed_order", "cancelled_order"))
        if "_chats" not in snap or snap.get("_chat_blocked"):
            missing.add("message")
        if "rating" not in snap:
            missing.add("rating")
        if not snap.get("balances"):
            missing.add("balance")
        if not snap.get("available_balances"):
            missing.add("available")
        for field in ("review", "disputed"):
            if field == "review" and "review_count" in snap:
                continue
            if field == "disputed" and "disputed" in snap.get("_orders", {}).values():
                continue
            if not any(field in info for info in (snap.get("_facts") or {}).values()):
                missing.add("review" if field == "review" else "dispute")
        for kind, label in cfg.NOTICES.items():
            enabled = prefs.get(kind, True)
            state = "🟢" if enabled else "🔴"
            if kind in missing:
                state += " · недоступно"
            lines.append(label + " — " + state)
            buttons.append(yes(label) if enabled else no(label))
        rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
        return (
            f"<b>{NOTIFY}</b> · ваши настройки\n" + "\n".join(lines),
            rows + [[yes(cfg.ALL_ON), no(cfg.ALL_OFF)], [nav(cfg.TEST_NOTICE)], *tail],
        )
    if page in {"sleep", "schedule"}:
        schedule = options.get("schedule") or {}
        days = ", ".join(cfg.DAYS[i] for i in schedule.get("days", []))
        info = ("🟢 Включено" if schedule.get("enabled") else "🔴 Выключено") if schedule else "Не настроено"
        details = f"📅 Расписание: {info}"
        if schedule:
            details += f"\n🕒 {schedule['start']}–{schedule['end']} МСК\n📆 {days}"
        if page == "schedule":
            rows = [[nav(cfg.EDIT_SCHEDULE)]]
            if schedule:
                rows.append([no(cfg.SCHEDULE_OFF) if schedule.get("enabled") else yes(cfg.SCHEDULE_ON)])
            return f"<b>{cfg.SCHEDULE}</b>\n{details}\nДни указывают начало интервала.", rows + tail
        manage = options.get("sleep_lots", True)
        pending = options.get("pending_lots", 0)
        showcase = options.get("showcase", manage)
        rows = [
            [no(cfg.SLEEP_OFF) if sleep else yes(cfg.SLEEP_ON)],
            [nav(cfg.SCHEDULE), nav(cfg.SLEEP_STATUS)],
        ]
        if not manage:
            lots = "Только пауза поднятия. Лоты остаются на витрине."
        elif showcase:
            lots = "Во сне Pilot скрывает все предложения. Настройки отдельных лотов сохраняются."
            lots += "\n" + visibility_text(options, sleep)
            if checked := options.get("visibility_check"):
                stamp = datetime.fromtimestamp(checked["time"], cfg.MSK).strftime("%d.%m %H:%M")
                view = "витрина скрыта" if checked["hidden"] else "витрина открыта"
                lots += f"\nПоследняя проверка · {stamp} МСК · {view}."
        else:
            lots = "Выбрана приостановка отдельных лотов. Часть предложений может остаться видимой."
            if options.get("sleep_problem"):
                lots += "\n⚠️ " + options["sleep_problem"]
        if options.get("lot_access") and not sleep and not pending:
            current = cfg.HIDE_SHOWCASE if showcase else cfg.MANAGE_LOTS if manage else cfg.PAUSE_ONLY
            rows.extend(
                [[nav(k)] for k in (cfg.HIDE_SHOWCASE, cfg.MANAGE_LOTS, cfg.PAUSE_ONLY) if k != current]
            )
        elif sleep or pending:
            lots += "\nИзменить режим можно после выхода из сна и сверки."
        if not sleep and options.get("unknown_sleep"):
            rows.append([nav(pu.CHECK_SLEEP)])
        override = options.get("sleep_override") or {}
        if override.get("until"):
            until = datetime.fromtimestamp(override["until"], cfg.MSK).strftime("%d.%m %H:%M")
            details += f"\nРучной режим до {until} МСК."
        individual = pending - int(options.get("visibility", "restored") != "restored")
        if individual > 0:
            lots += f"\nЛотов на паузе или на проверке · {individual}"
        return (
            f"<b>{SLEEP}</b> · {sleep_status}\n{details}\n\n{lots}\n"
            "Поднятие во сне остановлено. Оплаченные заказы продолжают обрабатываться.",
            rows + tail,
        )
    if page == "update":
        result = options.get("update") or {}
        latest = result.get("latest")
        status_text = result.get("error") or (
            "Доступно обновление."
            if result.get("newer")
            else "Новых версий нет."
            if latest
            else "Проверьте версию в main."
        )
        lines = [f"<b>{UPDATE}</b>", f"Текущая версия · {__version__}"]
        if latest:
            lines.append("Доступная версия · " + show_value(latest))
        lines.append(escape(status_text))
        rows = [[nav(cfg.CHECK_UPDATE)]]
        if options.get("maintenance"):
            lines.append(escape(options["maintenance"]))
        if result.get("newer") and options.get("managed"):
            rows.append([yes(cfg.INSTALL_UPDATE)])
        elif not options.get("managed"):
            lines.append("Установка из Telegram доступна в службе Pilot на VPS.")
        return "\n".join(lines), rows + tail
    if page == "reset":
        return (
            f"<b>{RESET}</b>\n\n<b>{cfg.RESET_STATS}</b>\nСчётчики плагинов и уведомлений "
            f"({options.get('notice_count', 0)}). История выдач сохранится.\n\n"
            f"<b>{cfg.FACTORY}</b>\nУдалит ключ, склады, шаблоны и настройки. Оставит бота и администраторов.\n\n"
            f"<b>{cfg.REMOVE}</b>\nУдалит эту установку, данные и локальные копии Pilot на VPS. "
            "Заказы и аккаунт FunPay сохранятся.",
            [[no(cfg.RESET_STATS)], [no(cfg.FACTORY)], [no(cfg.REMOVE)], *tail],
        )
    raise ValueError("Неизвестный экран.")
