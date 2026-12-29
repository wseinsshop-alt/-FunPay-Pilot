"""Russian Telegram reply-keyboard views. Escape every value outside the fixed UI vocabulary."""

import re
import time
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from html import escape

from . import __version__, adapter, updater
from .catalog import CATALOG, GROUPS, NOTICES, PLUGINS, available_methods, plugin_state
from .store import MSK
from .validation import format_minor

BACK = "◀️ Назад"
CANCEL = "❌ Отмена"
CONFIRM = "✅ Подтвердить"
MENU = "🧩 Плагины"
SETTINGS = "⚙️ Настройки"
ACCOUNT = "👤 Аккаунт"
SALES = "🛍 Продажи"
ON = "🟢 Включить"
OFF = "🔴 Выключить"
GOLD = "🔑 Golden Key"
SLEEP = "🌙 Спящий режим"
STOCK = "📦 Склады"
BIND = "🔗 Привязка лотов"
RESET = "🗑 Сброс"
BRAND = "🎨 Оформление"
UPDATE = "🔄 Обновление"
NOTIFY = "🔔 Уведомления"
INSTALL = "✅ Обновить"
CHECK = "🔄 Проверить версию"
ADD = "➕ Добавить ключ"
REPLACE = "🔑 Заменить ключ"
DISCONNECT = "🚫 Отключить ключ"
APPLY = "✅ Применить"
RETRY = "🔄 Повторить неудачные шаги"
SLEEP_ON = "🌙 Включить сейчас"
SLEEP_OFF = "☀️ Выключить сейчас"
SCHEDULE = "🕒 Расписание"
RESET_STATS = "📊 Сброс статистики"
FACTORY = "♻️ Заводской сброс"
REMOVE = "🚫 Полная отвязка"
PREVIOUS = "⬅️ Предыдущие"
NEXT = "Следующие ➡️"
SEP = "━━━━━━━━━━━━━━━━━━"
NODATA = "(нет данных)"
PAGE_SIZE = 6
DAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
STATUS = {
    "reserved": "зарезервировано",
    "sending": "передача начата",
    "unknown": "результат неизвестен",
    "error": "ошибка",
    "delivered": "выдано вручную",
    "retired": "списано без повторной выдачи",
    "cancelled": "отменено",
    "open": "открыто",
    "closed": "закрыто",
    "draft": "подготовлено к отправке в FunPay",
}

PAGES = {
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
    STOCK: "stocks",
    BIND: "bindings",
    "📝 Настроить ответы": "review_templates",
    "💳 Способы вывода": "methods",
    "📋 Мои обращения": "tickets",
    "📋 История выводов": "history",
    "📋 Резервы": "reserves",
    "📋 Мои склады": "warehouses",
    SCHEDULE: "schedule",
}
PAGES.update({name: p for p, (name, _) in PLUGINS.items()})
PARENT = {
    "home": "home",
    "settings": "home",
    "plugins": "home",
    "account": "plugins",
    "sales": "plugins",
    "stocks": "delivery",
    "bindings": "delivery",
    "review_templates": "review",
    "methods": "payout",
    "notices": "settings",
    "sleep": "settings",
    "reset": "settings",
    "gold": "settings",
    "branding": "settings",
    "update": "settings",
    "tickets": "support",
    "history": "payout",
    "reserves": "delivery",
    "warehouses": "stocks",
    "warehouse": "warehouses",
    "select": "bindings",
    "schedule": "sleep",
    "method": "methods",
    "ticket": "tickets",
    "reserve": "reserves",
}
PARENT.update({p: cat for p, (_, cat) in PLUGINS.items()})


def esc(value, limit=100):
    text = str(value)
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return escape(text, quote=False)


def nav(text):
    return text, "primary"


def yes(text):
    return text, "success"


def no(text):
    return text, "danger"


def state(value):
    return "🟢 Включён" if value else "🔴 Выключен"


def display_time(value):
    try:
        dt = (
            datetime.fromtimestamp(value, MSK)
            if type(value) in (float, int)
            else datetime.fromisoformat(value)
        )
        if dt.tzinfo is None:
            return NODATA
        return dt.astimezone(MSK).strftime("%d.%m.%Y %H:%M:%S МСК")
    except (ValueError, TypeError, OverflowError, OSError):
        return NODATA


def rating(snap):
    if type(snap.get("reviews")) is int and snap["reviews"] == 0:
        return "(нет отзывов)"
    try:
        value = Decimal(str(snap["rating"]).replace(",", "."))
        if not value.is_finite() or not 0 <= value <= 5:
            return NODATA
        stars = int(value.to_integral_value(rounding=ROUND_HALF_UP))
        return f"{value:.1f}/5 · " + "★" * stars + "☆" * (5 - stars)
    except (InvalidOperation, KeyError, ValueError):
        return NODATA


def money(value, currency):
    if isinstance(value, bool) or value is None:
        return NODATA
    text = str(value).strip().replace("\xa0", " ")
    match = re.fullmatch(r"([0-9][0-9 ]{0,20}(?:[.,][0-9]{1,8})?)\s*([A-Z]{3}|₽|\$|€)?", text)
    if not match:
        return NODATA
    amount = match[1].strip()
    if Decimal(amount.replace(" ", "").replace(",", ".")) == 0:
        amount = "0"
    code = match[2] or currency or ""
    return esc(f"{amount} {'₽' if code == 'RUB' else code}".strip())


def sales_summary(snap):
    summary = snap.get("sales_summary")
    if not isinstance(summary, dict) or not all(k in summary for k in ("completed", "cancelled")):
        return ""
    lines = ["<b>📈 Статистика продаж · загруженная страница</b>"]
    for key, label in (("completed", "Продажи"), ("cancelled", "Возвраты / отмены")):
        group = summary[key]
        if not isinstance(group, dict):
            return ""
        periods = []
        for field in ("day", "week", "month"):
            p = group.get(field, {})
            if p.get("uncertain", 1) == 0 and type(p.get("count")) is int:
                periods.append(str(p["count"]))
            else:
                periods.append("—")
        amounts = group.get("amounts", {})
        amount_text = ", ".join(money(v, k) for k, v in sorted(amounts.items())) if amounts else NODATA
        if group.get("unknown_prices"):
            amount_text += " (неполные данные)"
        lines.append(f"{label}: {' / '.join(periods)} · {amount_text}")
    lines.append("Возраст заказов: 24 ч / 7 дней / 30 дней. Суммы — по загруженной странице; — нет точных данных.")
    return "\n".join(lines) + "\n\n"


def dashboard(s, live, connected, count):
    snap = live.get("snapshot") or s.get("snapshot", {})
    account = snap.get("account") or "(не подключён)"
    currency = snap.get("currency")
    scope = " (загруженная страница)" if live.get("snapshot") or snap.get("scope") == "page" else ""
    if not connected and live.get("snapshot"):
        account = f"{account} · сохранённый снимок"
    elif not live.get("snapshot") and snap:
        account = f"{account} · локальный снимок"

    def counter(key):
        v = snap.get(key)
        return str(v) if type(v) is int and 0 <= v <= 10**9 else NODATA

    unknown = f"├ Прочие: {counter('unknown')}\n" if snap.get("unknown") else ""
    status = "🟢 Активен" if connected else "🔴 Неактивен"
    stamp = display_time(snap.get("observed_at")) if snap else display_time(time.time())
    caption = " · демо" if s.demo else ""
    return (
        f"<b>✈️ FunPay • Pilot{caption}</b>\nДобро пожаловать в панель управления!\n\n"
        f"👤 Аккаунт: {esc(account, 130)}\n⭐ Рейтинг: {rating(snap)}\n{SEP}\n"
        f"<b>💳 Финансы</b>\n├ Баланс: {money(snap.get('balance'), currency)}\n"
        f"├ Доступно к выводу: {money(snap.get('available'), currency)}\n└ Валюта: {esc(currency or NODATA)}\n\n"
        f"<b>📦 Заказы{scope}</b>\n├ Активные: {counter('active')}\n├ Завершённые: {counter('completed')}\n"
        f"├ Отменённые: {counter('cancelled')}\n{unknown}└ Всего: {counter('total')}\n\n"
        f"<b>🔌 Система</b>\n├ FunPay: {status}\n├ VPS: 🟢 Активен\n└ Активные плагины: {count}\n"
        f"{SEP}\n🕒 Обновлено: {stamp}",
        [[MENU, SETTINGS]],
    )


def stock_totals(s):
    rows = s.warehouses()
    return (
        f"├ Создано складов: {len(rows)}\n├ Привязано лотов: {len(s.bindings())}\n"
        f"└ Товаров в наличии: {sum(w['available'] for w in rows)}"
    )


def plugin_page(s, page):
    item = CATALOG[page]
    today, total = s.stats(page)
    text = f"<b>{item.title}</b>\n{item.description}\n{SEP}\n├ Статус: {plugin_state(s, page)}\n"
    rows = [[no(OFF) if s.enabled(page) else yes(ON)]]
    if page == "raise":
        pending = [
            v["due"] for v in s.get("raise_sections", {}).values() if v["active"] and v["due"] > time.time()
        ]
        if not s.get("raise_sections") and s.get("raise_due"):
            pending.append(s.get("raise_due"))
        due = display_time(min(pending)) if pending else "(не запланировано)"
        with s.tx() as c:
            last = c.execute(
                "SELECT max(ts) FROM stats WHERE plugin='raise' AND rowid>?", (s.get("stats_cursor", 0),)
            ).fetchone()[0]
        text += f"├ Последнее напоминание: {display_time(last)}\n├ Следующее: {due}\n"
    elif page == "review":
        for key, label in GROUPS:
            text += f"├ {label[2:]}: {esc(s.get('review:' + key) or '(не настроено)', 70)}\n"
        rows.append([nav("📝 Настроить ответы")])
    elif page == "delivery":
        text += stock_totals(s).replace("└", "├") + "\n"
        rows.extend([[nav(STOCK), nav(BIND)], [nav("📝 Шаблон выдачи")], [nav("📋 Резервы")]])
    elif page == "reminder":
        interval = s.get("reminder_interval")
        with s.tx() as c:
            waiting = c.execute("""SELECT count(*) FROM tasks t WHERE plugin='reminder' AND state='pending'
                            AND NOT EXISTS(SELECT 1 FROM notices WHERE task=t.id)""").fetchone()[0]
        text += f"├ Интервал: {str(interval) + ' мин.' if interval else '(не настроен)'}\n├ Ожидают отправки покупателю: {waiting}\n"
        text += "├ Минимум после выдачи: 1 ч. · до 10 попыток в сутки\n"
        rows.extend([[nav("🕒 Настроить интервал")], [nav("📝 Шаблон напоминания")]])
    elif page == "support":
        interval = s.get("support_interval")
        tickets = s.tickets()
        opened = sum(r["status"] == "open" for r in tickets)
        closed = sum(r["status"] == "closed" for r in tickets)
        text += (
            f"├ Время ожидания: {str(interval) + ' мин.' if interval else '(не настроено)'}\n"
            "├ Минимум после выдачи: 24 ч. · 1 попытка в сутки\n"
            f"├ Открытые обращения: {opened}\n├ Закрытые обращения: {closed}\n├ Всего обращений: {opened + closed}\n"
        )
        rows.extend([[nav("🕒 Время ожидания")], [nav("📋 Мои обращения")]])
    elif page == "payout":
        t = s.get("payout_threshold")
        minimum = format_minor(t["minor"], t["currency"]) if t else "(не задана)"
        value = s.get("available:" + t["currency"]) if t else None
        available = format_minor(value["minor"], t["currency"]) if value else NODATA
        method = s.get("payout_method")
        label = esc(method or "(не выбран)")
        if method and method not in available_methods(s):
            label += " · доступность не подтверждена"
        text += (
            f"├ Доступно к выводу: {available}\n├ Минимальная сумма: {minimum}\n└ Способ вывода: {label}\n{SEP}\n"
            f"<b>📊 Статистика</b>\n├ Выведено сегодня: {NODATA}\n├ Выведено всего: {NODATA}\n"
            f"├ Последний вывод: {NODATA}\n"
        )
        rows.extend(
            [[nav("💰 Минимальная сумма")], [nav("💳 Способы вывода")], [nav("📋 История выводов")]]
        )
    text += f"├ {item.counter} сегодня: {today}\n└ {item.counter} всего: {total}"
    return text, [*rows, [nav(BACK)]]


def page_items(s, page):
    if page in ("select", "warehouses", "stocks"):
        return s.warehouses()
    if page == "bindings":
        return s.bindings()
    if page == "reserves":
        return s.reservations()
    if page == "tickets":
        return s.tickets()
    return []


def item_button(page, item):
    if page in ("select", "warehouses"):
        return f"📦 №{item['id']} · {item['name'][:35]}"
    if page == "tickets":
        return f"🎫 #{item['order_id']}"
    return f"🧾 #{item['order_id']}"


def item_label(page, item):
    if page == "bindings":
        return f"Лот #{esc(item['lot'])} → №{item['id']} {esc(item['name'])}"
    if page in ("tickets", "reserves"):
        info = f"#{esc(item['order_id'])} · {STATUS.get(item['status' if page == 'tickets' else 'state'], NODATA)}"
        if page == "tickets":
            return info + (" · " + esc(item["external_id"]) if item["external_id"] else "")
        return info + f" · {item['qty']} шт."
    return (
        f"📦 №{item['id']} {esc(item['name'])}\n"
        f"В наличии {item['available']} · резерв {item['reserved']} · выдано {item['delivered']} · лотов {item['bound']}"
    )


def list_page(s, page, index):
    items = page_items(s, page)
    last = max(0, (len(items) - 1) // PAGE_SIZE)
    index = min(max(index, 0), last)
    visible = items[index * PAGE_SIZE : (index + 1) * PAGE_SIZE]
    title = {
        "stocks": STOCK,
        "warehouses": "📋 Мои склады",
        "bindings": BIND,
        "select": "📦 Выберите склад",
        "tickets": "📋 Мои обращения",
        "reserves": "📋 Резервы",
    }[page]
    empty = {
        "tickets": "Обращений пока нет.",
        "reserves": "Резервов пока нет.",
        "bindings": "Нет привязок.",
    }
    text = f"<b>{title}</b>\n"
    if page == "tickets":
        opened = sum(r["status"] == "open" for r in items)
        closed = sum(r["status"] == "closed" for r in items)
        text += f"Открыто {opened} · закрыто {closed} · всего {opened + closed}\nОбращения направляются в поддержку FunPay, если отправка разрешена на VPS. Неопределённые результаты проверяются вручную.\n"
    if page == "stocks":
        text += "Создайте склад, указав название, и загрузите TXT-файл. Одна строка — один разрешённый код.\n"
    if page == "bindings":
        text += "Выберите склад для своего лота. Перед сохранением проверьте ID лота.\n"
    text += (
        SEP
        + "\n"
        + ("\n".join(item_label(page, item) for item in visible) or empty.get(page, "📂 Складов пока нет."))
    )
    rows = []
    if page == "stocks":
        rows = [[nav("➕ Создать склад")], [nav("📋 Мои склады")]]
    elif page == "bindings":
        rows = [[nav("➕ Добавить привязку")], [nav("✏️ Изменить привязку")], [no("🗑 Удалить привязку")]]
    else:
        rows = [[nav(item_button(page, item))] for item in visible]
        if page == "reserves":
            rows.append([nav("➕ Создать резерв")])
    if last:
        text += f"\nСтраница {index + 1} из {last + 1}"
        rows.append(([nav(PREVIOUS)] if index else []) + ([nav(NEXT)] if index < last else []))
    return text, [*rows, [nav(BACK)]]


def _update(target, check_error):
    rows = []
    latest = target.version if target else "(не проверено)"
    fresh = (
        target is not None and updater.update_available(target.version) and target.commit != updater.COMMIT
    )
    if check_error:
        status = esc(check_error, 200)
    elif not target:
        status = "Нажмите «Проверить версию», чтобы узнать, есть ли обновление."
    elif fresh:
        status = "Доступна новая версия."
    elif updater.version_tuple(target.version) < updater.version_tuple(__version__):
        status = "Запущена более новая версия. Откат не предлагается."
    elif updater.COMMIT and target.commit != updater.COMMIT:
        status = "Версия та же, коммит main отличается."
    else:
        status = "🟢 Установлена последняя версия"
    text = (
        f"<b>{UPDATE}</b>\n{SEP}\n├ Текущая версия: {__version__} · {updater.COMMIT[:10] or 'локально'}\n"
        f"├ Последняя версия: {latest}"
        + (f" · {target.commit[:10]}" if target else "")
        + f"\n└ Статус: {status}\n{SEP}"
    )
    if updater.result():
        text += "\nСлужба: " + esc(updater.status(), 300)
    if not updater.installed():
        text += "\nОбновление из Telegram пока не настроено на VPS."
    elif updater.busy():
        text += "\nОбновление или обслуживание уже запрошено."
    elif fresh and not check_error:
        text += "\nУстановить последнюю версию FunPay • Pilot?"
        rows.append([yes(INSTALL)])
    return text, [*rows, [nav(CHECK)], [nav(BACK)]]


def render(s, page, uid=0, *, index=0, selected=None, target=None, check_error="", retry=False):
    with s.tx():
        return _render(s, page, uid, index, selected, target, check_error, retry)


def _render(s, page, uid, index, selected, target, check_error, retry):
    tail = [[nav(BACK)]]
    live = s.get("funpay_live", {})
    connected = adapter.active(live)
    status = "🟢 Активен" if connected else "🔴 Неактивен"
    if page == "home":
        return dashboard(s, live, connected, sum(s.enabled(p) for p in PLUGINS))
    if page == "settings":
        return (
            f"<b>{SETTINGS}</b>\nУправление аккаунтом, оформлением и работой системы FunPay • Pilot.\n{SEP}\n"
            f"├ FunPay: {status}\n├ VPS: 🟢 Активен\n├ Версия бота: {__version__}\n"
            f"└ Спящий режим: {state(s.get('sleep', False))}\n{SEP}\nВыберите необходимый раздел в меню ниже.",
            [[nav(GOLD), nav(BRAND)], [nav(UPDATE), nav(NOTIFY)], [nav(SLEEP), nav(RESET)], *tail],
        )
    if page in ("plugins", "account", "sales"):
        title, body = {
            "plugins": (
                MENU,
                "Добро пожаловать в центр автоматизации!\n\nЗдесь вы можете управлять плагинами и настраивать автоматизацию вашего магазина FunPay.",
            ),
            "account": (
                ACCOUNT,
                "Добро пожаловать в раздел автоматизации аккаунта!\n\nЗдесь вы можете настроить продвижение лотов, ответы на отзывы, напоминания покупателям, взаимодействие с поддержкой FunPay и уведомления о готовности средств к выводу.",
            ),
            "sales": (
                SALES,
                "Добро пожаловать в раздел автоматизации продаж!\n\nЗдесь вы можете управлять складами, привязывать товары к лотам и настраивать выдачу покупателям.",
            ),
        }[page]
        names = [(p, n) for p, (n, cat) in PLUGINS.items() if page == "plugins" or cat == page]
        active = sum(s.enabled(p) for p, _ in names)
        text = (
            f"<b>{title}</b>\n{body}\n{SEP}\n<b>📊 Состояние плагинов</b>\n"
            f"├ Всего плагинов: {len(names)}\n├ Активных: {active}\n└ Неактивных: {len(names) - active}"
        )
        if page == "sales":
            text += "\n\n<b>📦 Состояние складов</b>\n" + stock_totals(s)
        if page == "plugins":
            return text + f"\n{SEP}\nВыберите категорию в меню ниже.", [[nav(ACCOUNT), nav(SALES)], *tail]
        rows = [[yes(n) if s.enabled(p) else no(n)] for p, n in names]
        return text + f"\n{SEP}\nВыберите плагин в меню ниже.", rows + tail
    if page in PLUGINS:
        return plugin_page(s, page)
    if page in {"stocks", "warehouses", "select", "bindings", "tickets", "reserves"}:
        return list_page(s, page, index)
    if page == "warehouse":
        w = s.get_warehouse(selected)
        return (
            "<b>📦 Склад</b>\n" + item_label(page, w),
            [[nav("➕ Пополнить TXT")], [nav("✏️ Переименовать склад")], [no("🗑 Удалить склад")], *tail],
        )
    if page == "reserve":
        r = next((x for x in s.reservations() if x["order_id"] == selected), None)
        if not r:
            raise ValueError("Нет такого резерва.")
        rows = []
        if r["state"] in {"reserved", "sending", "error", "unknown"} and not s.order_blocked(selected):
            rows.append([yes("✅ Отметить выдачу")])
        if r["state"] == "reserved":
            rows.append([no("🚫 Отменить резерв")])
        elif r["state"] == "sending":
            rows.append([no("❓ Результат неизвестен")])
        return (
            f"<b>📦 Заказ {esc(selected)}</b>\nЛот #{esc(r['lot'])} · {r['qty']} шт.\n"
            f"Состояние: {STATUS.get(r['state'], NODATA)}\n{display_time(r['created'])}\n"
            "Коды доступны только в локальном терминале. Проверьте доставку и статус заказа вручную.",
            rows + tail,
        )
    if page == "ticket":
        r = next((x for x in s.tickets() if x["order_id"] == selected), None)
        if not r:
            raise ValueError("Нет такого обращения.")
        text = (
            f"<b>🎫 Заказ #{esc(selected)}</b>\nID задачи: support:{esc(selected)}\n"
            f"Статус: {STATUS[r['status']]}\nНомер обращения: {esc(r['external_id'] or NODATA)}\n"
            f"Создано: {display_time(r['created'])}\nИзменено: {display_time(r['updated'])}"
        )
        rows = []
        if r["status"] == "draft":
            with s.tx() as c:
                draft = c.execute(
                    "SELECT message FROM tasks WHERE id=?", ("support:" + selected,)
                ).fetchone()
            text += "\n\n" + esc(draft[0] if draft else NODATA, 500)
            rows.append([nav("📝 Указать номер обращения")])
        if r["status"] == "open":
            rows.append([yes("✅ Отметить закрытие")])
        return text, rows + tail
    if page == "review_templates":
        text = "<b>📝 Шаблоны отзывов</b>\nНастройте ответ для каждой группы оценок.\n" + SEP
        for (key, name), stars in zip(GROUPS, ("4–5 ★", "3 ★", "1–2 ★"), strict=True):
            text += f"\n{name} · {stars}\n{esc(s.get('review:' + key) or '(не настроено)', 120)}"
        return text, [[nav(name)] for _, name in GROUPS] + tail
    if page == "methods":
        methods = available_methods(s)
        saved = s.get("payout_method")
        text = "<b>💳 Способы вывода</b>\n"
        rows = []
        if methods:
            text += "Демонстрационный режим. Выберите предпочтительный способ вывода. Доступность на FunPay не проверяется.\n" + SEP
            for m in methods:
                text += f"\n{m} — " + ("🟢 основной" if m == saved else "🔴 не выбран")
                rows.append([yes(m) if m == saved else no(m)])
        else:
            text += "Доступные способы вывода пока не подтверждены. Не отправляйте платёжные реквизиты в чат."
            if saved:
                text += "\nСохранённое предпочтение недоступно и не было заменено."
                rows.append([no("🗑 Удалить способ")])
        return text, rows + tail
    if page == "method" and selected in available_methods(s):
        main = s.get("payout_method") == selected
        rows = [] if main else [[yes("⭐ Сделать основным")]]
        if selected in s.get("saved_methods", []) or main:
            rows.append([no("🗑 Удалить способ")])
        return (
            f"<b>{selected}</b>\nДемонстрация · {'основной' if main else 'не выбран'}\n"
            "Реальная доступность и комиссия неизвестны. Меняется только локальная отметка.",
            rows + tail,
        )
    if page == "history":
        return (
            "<b>📋 История выводов</b>\n(нет данных)\nИстория переводов пока недоступна. Бот не переводит средства.",
            tail,
        )
    if page == "notices":
        text = f"<b>{NOTIFY}</b>\nВыберите, о каких событиях сообщать.\n{SEP}"
        buttons = []
        for kind, name in NOTICES.items():
            value = s.notice(uid, kind)
            text += f"\n{name} — " + ("🟢" if value else "🔴")
            buttons.append(yes(name) if value else no(name))
        text += (
            f"\n{SEP}\n🟢 Включено · 🔴 Выключено\n"
            "Споры, отзывы и доступная сумма — только локальные данные. "
            "Сведения с сайта недоступны без подтверждённого доступа."
        )
        rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
        return text, [*rows, [yes("🔔 Включить всё"), no("🔕 Выключить всё")], *tail]
    if page in ("sleep", "schedule"):
        active = s.get("sleep", False)
        schedule = s.get("sleep_schedule")
        days = "Не настроено"
        period = "(не указано)"
        if schedule:
            days = (
                ("Включено" if schedule.get("enabled", True) else "Выключено")
                + " · "
                + ", ".join(DAYS[i] for i in schedule["days"])
            )
            period = f"{esc(schedule['start'])}–{esc(schedule['end'])} МСК"
        info = f"📅 Расписание: {days}\n🕒 Время: {period}\n{SEP}"
        if page == "schedule":
            rows = [[nav("✏️ Настроить расписание")]]
            if schedule:
                rows.append(
                    [
                        no("🔴 Выключить расписание")
                        if schedule.get("enabled", True)
                        else yes("🟢 Включить расписание")
                    ]
                )
            return f"<b>{SCHEDULE}</b>\n{info}", rows + tail
        return (
            f"<b>{SLEEP}</b>\nПриостанавливает локальные напоминания. Лоты на сайте не меняются.\n{SEP}\n"
            f"🔘 Статус: {state(active)}\n📦 Отключено лотов: 0\n\n{info}",
            [[no(SLEEP_OFF) if active else yes(SLEEP_ON)], [nav(SCHEDULE)], *tail],
        )
    if page == "reset":
        return (
            f"<b>{RESET}</b>\nВыберите необходимый способ очистки данных.\n{SEP}\n"
            f"<b>{RESET_STATS}</b>\nОбнулит локальные счётчики плагинов и уведомлений. Аккаунт, склады, шаблоны, настройки, таймеры и защита от дублей сохраняются.\n{SEP}\n"
            f"<b>{FACTORY}</b>\nУдалит ключ, все локальные профили, склады, товары, шаблоны, привязки, статистику, расписания и настройки. Отключит плагины. Токен, администраторы и служба останутся.\n{SEP}\n"
            f"<b>{REMOVE}</b>\nОстановит проект и удалит его службы, код, ключ, базу, склады, резервные копии и настройки на VPS. Бот прекратит работу.\n"
            f"⚠️ Отвязка необратима. Аккаунт и лоты на FunPay не удаляются.\n{SEP}",
            [[no(RESET_STATS)], [no(FACTORY)], [no(REMOVE)], *tail],
        )
    if page == "gold":
        configured = adapter.key_configured(s)
        rows = [[yes(REPLACE if configured else ADD)]]
        if configured:
            rows.append([no(DISCONNECT)])
        key_status = "🟢 Сохранён" if configured else "⚪ Не добавлен"
        if adapter.local_key_pending(s):
            connection = "⚪ Не проверен"
        else:
            connection = status
        reason = live.get("reason", "") if adapter.permitted() else "Локальный режим · без запросов к FunPay."
        return (
            f"<b>{GOLD}</b>\n{SEP}\n"
            f"├ Ключ: {key_status}\n└ FunPay: {connection}\n\n"
            + (esc(reason, 240) + "\n\n" if reason else "")
            + (
                "Нажмите «Заменить ключ» или «Добавить ключ». Ключ хранится на VPS в зашифрованном виде."
                if adapter.chat_input_allowed()
                else "Ввод в Telegram отключён. Введите ключ в терминале VPS: funpay-pilot-ctl key."
            ),
            rows + tail,
        )
    if page == "branding":
        if not connected or not live.get("snapshot", {}).get("account"):
            return (
                f"<b>{BRAND}</b>\n⚠️ Для применения оформления необходимо подключить аккаунт FunPay.",
                [[nav(GOLD), nav(BACK)]],
            )
        return (
            f"<b>{BRAND}</b>\nУстановить фирменное оформление FunPay • Pilot?\n{SEP}\n"
            f"Будут обновлены:\n├ Аватарка бота\n├ Название бота\n└ Описание бота\n{SEP}\n"
            "Подтвердите права на название и изображение, затем нажмите «Применить».",
            [[yes(RETRY if retry else APPLY), no(CANCEL)]],
        )
    if page == "update":
        return _update(target, check_error)
    raise ValueError("Экран устарел.")
