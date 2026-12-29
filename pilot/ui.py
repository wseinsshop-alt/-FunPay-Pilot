"""Exact agreed main screens; unavailable actions never simulate success."""
from html import escape
from datetime import datetime
from zoneinfo import ZoneInfo
from . import __version__, settings as cfg, branding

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
PLUGINS = {
    "raise": ("🚀 Автоподнятие лотов", "account"),
    "review": ("⭐ Автоответ на отзывы", "account"),
    "reminder": ("⏳ Автонапоминание", "account"),
    "support": ("🎫 Автообращение", "account"),
    "payout": ("💸 Автовывод", "account"),
    "delivery": ("📦 Автовыдача", "sales"),
}
LINKS = {MENU:"plugins", SETTINGS:"settings", ACCOUNT:"account", SALES:"sales",
         GOLD:"gold", BRAND:"branding", UPDATE:"update", NOTIFY:"notices",
         SLEEP:"sleep", RESET:"reset", **{v[0]: k for k,v in PLUGINS.items()}}
PARENTS = {"plugins":"home", "settings":"home", "account":"plugins", "sales":"plugins",
           "gold":"settings", "branding":"settings", "update":"settings",
           "notices":"settings", "sleep":"settings", "reset":"settings",
           "schedule":"sleep", **{k:v[1] for k,v in PLUGINS.items()}}
def nav(t): return (t,"primary")
def yes(t): return (t,"success")
def no(t): return (t,"danger")
def values(rows):
    return {i if isinstance(i,str) else i[0] for row in rows for i in row}
def show_value(value):
    return "(нет данных)" if value is None or value == "" else escape(str(value)[:100])
def money_text(snap, field, fallback):
    amounts = snap.get(field)
    if isinstance(amounts, dict):
        parts = [show_value(amounts[c]) + " " + symbol for c, symbol in
                 (("RUB", "₽"), ("USD", "$"), ("EUR", "€"))
                 if c in amounts and amounts[c] is not None and amounts[c] != ""]
        if parts:
            return ", ".join(parts)
    return show_value(snap.get(fallback))


def present(value):
    return value is not None and value != "" and not isinstance(value, bool)


def section(title, rows):
    rows = [(label, value) for label, value in rows if present(value)]
    if not rows:
        return ""
    return title + "\n" + "\n".join(
        ("└ " if i == len(rows) - 1 else "├ ") + label + ": " + str(value)
        for i, (label, value) in enumerate(rows)
    )


def optional_money(snap, field, fallback):
    result = money_text(snap, field, fallback)
    return None if result == "(нет данных)" else result


def connection_success(snap):
    return "✅ Аккаунт FunPay успешно подключён!"


def statistics_section(snap, key, title):
    group = snap.get("sales_stats", {}).get(key, {})
    rows = []
    for period, label in (("day", "За 24 часа"), ("week", "За 7 дней"),
                          ("month", "За 30 дней"), ("page", "Учтено")):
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
    if page == "home":
        account = escape(str(snap.get("account") or "(не подключён)")[:100])
        if snap.get("account") and not connected:
            account += " · сохранённый снимок"
        lines = [
            "<b>✈️ FunPay • Pilot</b>\nДобро пожаловать в панель управления!",
            "👤 Аккаунт: " + account,
        ]
        if present(snap.get("id")):
            lines[-1] += "\n🆔 ID: " + show_value(snap["id"])
        finance = section("<b>💳 Финансы</b>", [
            ("Баланс", optional_money(snap, "balances", "balance")),
            ("Доступно к выводу", optional_money(snap, "available_balances", "available")),
            ("Валюта", show_value(snap["currency"]) if present(snap.get("currency")) else None),
        ])
        scope = " · недавние" if snap.get("scope") == "page" else ""
        orders = section("<b>📦 Заказы" + scope + "</b>", [
            (label, show_value(snap[key]) if type(snap.get(key)) is int else None)
            for key, label in (("active", "Активные"), ("completed", "Завершённые"),
                               ("cancelled", "Отменённые"), ("unknown", "Прочие"), ("total", "Учтено"))
            if key != "unknown" or snap.get("unknown", 0) > 0
        ])
        lines[-1] += "\n" + SEP
        lines.extend(block for block in (finance, orders,
                     statistics_section(snap, "completed", "<b>📈 Недавние продажи</b>"),
                     statistics_section(snap, "cancelled", "<b>↩️ Недавние возвраты</b>")) if block)
        system = "<b>🔌 Система</b>\n├ FunPay: " + status + "\n├ VPS: 🟢 Активен\n└ Активные плагины: 0"
        if type(snap.get("observed_at")) in (int, float):
            stamp = datetime.fromtimestamp(snap["observed_at"], ZoneInfo("Europe/Moscow")).strftime("%d.%m.%Y %H:%M:%S МСК")
            system += "\n" + SEP + "\n🕒 Обновлено: " + stamp
        lines.append(system)
        return "\n\n".join(lines), [[MENU, SETTINGS], [nav(REFRESH)]]
    if page == "settings":
        return (
            f"<b>{SETTINGS}</b>\nУправление аккаунтом, оформлением и работой системы FunPay • Pilot.\n{SEP}\n"
            f"├ FunPay: {status}\n├ VPS: 🟢 Активен\n├ Версия бота: {__version__}\n"
            f"└ Спящий режим: {sleep_status}\n{SEP}\nВыберите необходимый раздел в меню ниже.",
            [[nav(GOLD),nav(BRAND)],[nav(UPDATE),nav(NOTIFY)],[nav(SLEEP),nav(RESET)],*tail],
        )
    if page in {"plugins","account","sales"}:
        title,body = {
            "plugins":(MENU,"Добро пожаловать в центр автоматизации!\n\nЗдесь вы можете управлять плагинами и настраивать автоматизацию вашего магазина FunPay."),
            "account":(ACCOUNT,"Добро пожаловать в раздел автоматизации аккаунта!\n\nЗдесь вы можете настроить продвижение лотов, ответы на отзывы, напоминания покупателям, взаимодействие с поддержкой FunPay и уведомления о готовности средств к выводу."),
            "sales":(SALES,"Добро пожаловать в раздел автоматизации продаж!\n\nЗдесь вы можете управлять складами, привязывать товары к лотам и настраивать автоматическую выдачу покупателям."),
        }[page]
        names = [name for name,group in PLUGINS.values() if page == "plugins" or group == page]
        text = f"<b>{title}</b>\n{body}\n{SEP}\n<b>📊 Состояние плагинов</b>\n├ Всего плагинов: {len(names)}\n├ Активных: 0\n└ Неактивных: {len(names)}"
        if page == "sales":
            text += "\n\n<b>📦 Состояние складов</b>\n├ Создано складов: 0\n├ Привязано лотов: 0\n└ Товаров в наличии: 0"
        if page == "plugins":
            return text+f"\n{SEP}\nВыберите категорию в меню ниже.",[[nav(ACCOUNT),nav(SALES)],*tail]
        return text+f"\n{SEP}\nВыберите плагин в меню ниже.",[[no(n)] for n in names]+tail
    if page == "gold":
        rows = [[yes(REPLACE if configured else ADD)]]
        if configured: rows.append([no(DISCONNECT)])
        note = "Ключ проверяется при подключении." if read_allowed else "Сетевое чтение ещё не разрешено в конфигурации сервера."
        return f"<b>{GOLD}</b>\n{SEP}\nFunPay: {status}\n{note}", rows+tail
    if page == "branding":
        if not connected:
            return f"<b>{BRAND}</b>\n⚠️ Для применения оформления необходимо подключить аккаунт FunPay.", [[nav(GOLD),nav(BACK)]]
        return (
            f"<b>{BRAND}</b>\nУстановить фирменное оформление FunPay • Pilot?\n{SEP}\n"
            f"Будут обновлены:\n├ Аватарка бота\n├ Название бота\n└ Описание бота\n{SEP}\n"
            + escape(branding.description(str(snap.get("account","")))) + f"\n{SEP}",
            [[yes(cfg.APPLY), no(CANCEL)]],
        )
    if page == "notices":
        prefs = options.get("notices", {})
        lines = []
        buttons = []
        for kind, label in cfg.NOTICES.items():
            enabled = prefs.get(kind, True)
            state = "🟢" if enabled else "🔴"
            if kind in cfg.UNAVAILABLE or (kind=="message" and snap.get("_chat_blocked")):
                state += " · недоступно"
            elif kind=="available" and not snap.get("available_balances"):
                state += " · нет данных"
            lines.append(label + " — " + state)
            buttons.append(yes(label) if enabled else no(label))
        rows = [buttons[i:i+2] for i in range(0,len(buttons),2)]
        return (f"<b>{NOTIFY}</b>\nВыберите, о каких событиях сообщать.\n{SEP}\n"
                + "\n".join(lines) + f"\n{SEP}\n🟢 Включено · 🔴 Выключено",
                rows + [[yes(cfg.ALL_ON),no(cfg.ALL_OFF)],*tail])
    if page in {"sleep", "schedule"}:
        schedule = options.get("schedule") or {}
        days = ", ".join(cfg.DAYS[i] for i in schedule.get("days", []))
        info = ("🟢 Включено" if schedule.get("enabled") else "🔴 Выключено") if schedule else "Не настроено"
        period = (schedule["start"]+"–"+schedule["end"]+" МСК") if schedule else "(не указано)"
        details = f"📅 Расписание: {info}\n🕒 Время: {period}" + (f"\n📆 Дни: {days}" if days else "")
        if page == "schedule":
            rows = [[nav(cfg.EDIT_SCHEDULE)]]
            if schedule:
                rows.append([no(cfg.SCHEDULE_OFF) if schedule.get("enabled") else yes(cfg.SCHEDULE_ON)])
            return f"<b>{cfg.SCHEDULE}</b>\n{SEP}\n{details}\n{SEP}", rows+tail
        return (f"<b>{SLEEP}</b>\n{SEP}\n🔘 Статус: {sleep_status}\n📦 Изменение лотов пока не подключено.\n\n"
                f"{details}\n{SEP}\nРежим сохраняется и переключается по расписанию. Плагины подключим отдельно.",
                [[no(cfg.SLEEP_OFF) if sleep else yes(cfg.SLEEP_ON)],[nav(cfg.SCHEDULE)],*tail])
    if page == "update":
        result = options.get("update") or {}
        latest = result.get("latest")
        status_text = result.get("error") or ("Доступна новая тестовая сборка." if result.get("newer") else
                      "🟢 Установлена последняя версия" if latest else "Нажмите «Проверить версию».")
        return (f"<b>{UPDATE}</b>\n{SEP}\n├ Текущая версия: {__version__}\n"
                f"├ Последняя версия: {show_value(latest)}\n└ Статус: {escape(status_text)}\n{SEP}\n"
                "Для установки новой сборки используйте install.sh на VPS. Данные и настройки сохраняются.",
                [[nav(cfg.CHECK_UPDATE)],*tail])
    if page == "reset":
        return (f"<b>{RESET}</b>\nВыберите необходимый способ очистки данных.\n{SEP}\n"
                f"<b>{cfg.RESET_STATS}</b>\nОбнулит локальные счётчики (уведомлений отправлено: {options.get('notice_count',0)}). "
                f"Данные FunPay не изменятся.\n{SEP}\n"
                f"<b>{cfg.FACTORY}</b>\nУдалит ключ и локальные настройки. Telegram-бот продолжит работу.\n{SEP}\n"
                f"<b>{cfg.REMOVE}</b>\nДля полного удаления используйте uninstall.sh на VPS. "
                "Аккаунт FunPay не удаляется.\n"+SEP,
                [[no(cfg.RESET_STATS)],[no(cfg.FACTORY)],[no(cfg.REMOVE)],*tail])
    title = PLUGINS[page][0] if page in PLUGINS else next((k for k,v in LINKS.items() if v==page),"Настройки")
    return f"<b>{title}</b>\n{SEP}\nРаздел пока не реализован в новой сборке.",tail
