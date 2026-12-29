"""Exact agreed main screens; unavailable actions never simulate success."""
from html import escape
from datetime import datetime
from zoneinfo import ZoneInfo
from . import __version__

SEP = "━━━━━━━━━━━━━━━━━━"
MENU, SETTINGS = "🧩 Плагины", "⚙️ Настройки"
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
           **{k:v[1] for k,v in PLUGINS.items()}}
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


def render(page, snap=None, *, connected=False, configured=False, read_allowed=False):
    snap = snap or {}
    tail = [[nav(BACK)]]
    status = "🟢 Активен" if connected else "🔴 Неактивен"
    if page == "home":
        account = escape(str(snap.get("account") or "(не подключён)")[:100])
        if snap.get("account") and not connected:
            account += " · сохранённый снимок"
        dt = datetime.fromtimestamp(snap.get("observed_at") or datetime.now().timestamp(), ZoneInfo("Europe/Moscow"))
        stamp = dt.strftime("%d.%m.%Y %H:%M:%S МСК")
        score = show_value(snap.get("rating"))
        if snap.get("rating") is not None:
            try:
                n = float(snap["rating"])
                if 0 < n <= 5:
                    score = f"{n:g}/5 · " + "★" * round(n) + "☆" * (5-round(n))
            except (TypeError, ValueError):
                pass
        money = money_text(snap, "balances", "balance")
        scope = " (загруженная страница)" if snap.get("scope") == "page" else ""
        return (
            f"<b>✈️ FunPay • Pilot</b>\nДобро пожаловать в панель управления!\n\n"
            f"👤 Аккаунт: {account}\n⭐ Рейтинг: {score}\n{SEP}\n"
            f"<b>💳 Финансы</b>\n├ Баланс: {money}\n"
            f"├ Доступно к выводу: {money_text(snap, 'available_balances', 'available')}\n"
            f"└ Валюта: {show_value(snap.get('currency'))}\n\n"
            f"<b>📦 Заказы{scope}</b>\n├ Активные: {show_value(snap.get('active'))}\n"
            f"├ Завершённые: {show_value(snap.get('completed'))}\n"
            f"├ Отменённые: {show_value(snap.get('cancelled'))}\n"
            f"└ Всего: {show_value(snap.get('total'))}\n\n"
            f"<b>🔌 Система</b>\n├ FunPay: {status}\n├ VPS: 🟢 Активен\n"
            f"└ Активные плагины: 0\n{SEP}\n🕒 Обновлено: {stamp}",
            [[MENU,SETTINGS]],
        )
    if page == "settings":
        return (
            f"<b>{SETTINGS}</b>\nУправление аккаунтом, оформлением и работой системы FunPay • Pilot.\n{SEP}\n"
            f"├ FunPay: {status}\n├ VPS: 🟢 Активен\n├ Версия бота: {__version__}\n"
            f"└ Спящий режим: 🔴 Выключен\n{SEP}\nВыберите необходимый раздел в меню ниже.",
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
    if page == "branding" and not connected:
        return f"<b>{BRAND}</b>\n⚠️ Для применения оформления необходимо подключить аккаунт FunPay.", [[nav(GOLD),nav(BACK)]]
    title = PLUGINS[page][0] if page in PLUGINS else next((k for k,v in LINKS.items() if v==page),"Настройки")
    return f"<b>{title}</b>\n{SEP}\nРаздел пока не реализован в новой сборке.",tail
