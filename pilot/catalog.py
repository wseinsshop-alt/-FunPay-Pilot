"""Registry shared by the menu, scheduler, and persistent settings."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Plugin:
    title: str
    category: str
    description: str
    counter: str


CATALOG = {
    "raise": Plugin(
        "🚀 Автоподнятие лотов",
        "account",
        "Напоминает о доступном поднятии. Лоты на сайте не меняются.",
        "Напоминаний",
    ),
    "review": Plugin(
        "⭐ Автоответ на отзывы",
        "account",
        "Готовит локальные черновики без публикации на сайте.",
        "Черновиков",
    ),
    "delivery": Plugin(
        "📦 Автовыдача",
        "sales",
        "Локальный резерв и ручная отметка выдачи. Бот не отправляет товары покупателям.",
        "Выдано единиц",
    ),
    "reminder": Plugin(
        "⏳ Автонапоминание",
        "account",
        "Отправляет напоминание только покупателю после отмеченной доставки и проверки статуса заказа.",
        "Напоминаний",
    ),
    "support": Plugin(
        "🎫 Автообращение",
        "account",
        "Создаёт обращение в поддержку FunPay после выдачи, задержки и проверки статуса заказа.",
        "Срабатываний",
    ),
    "payout": Plugin(
        "💸 Автовывод",
        "account",
        "Оповещает о пороге по локальной доступной сумме. Переводы не выполняются.",
        "Оповещений",
    ),
}
PLUGINS = {key: (p.title, p.category) for key, p in CATALOG.items()}
NOTICES = {
    "new_order": "📦 Новый заказ",
    "confirmed": "✅ Завершение заказа",
    "cancelled": "❌ Отмена заказа",
    "disputed": "⚖️ Открытие спора",
    "unread_chat": "💬 Новое сообщение",
    "review": "⭐ Новый отзыв",
    "rating": "📉 Изменение рейтинга",
    "balance": "💰 Изменение баланса",
    "available": "💸 Средства к выводу",
    "plugins": "🧩 События плагинов",
    "updates": "🔄 Обновления бота",
    "system": "⚠️ Ошибки системы",
    "key": "🔑 Ошибка Golden Key",
}
NOTICE = list(NOTICES.values())
GROUPS = (("positive", "🟢 Положительные"), ("neutral", "🟡 Нейтральные"), ("negative", "🔴 Отрицательные"))
METHODS = ("💳 Банковская карта", "🏦 СБП", "💵 USDT")


def available_methods(store):
    # No supported source of method availability for a real account.
    return METHODS if store.demo else ()


def missing(store, plugin):
    if plugin == "raise" and not store.get("raise_interval") and not store.get("raise_sections"):
        return "Не заданы разрешённые сроки по разделам. Добавьте локальное событие raise_slot."
    if plugin == "review" and not any(store.get("review:" + key) for key, _ in GROUPS):
        return "Настройте хотя бы один шаблон ответа."
    if plugin == "delivery":
        if not store.warehouses():
            return "Создайте склад."
        if not store.bindings():
            return "Добавьте привязку лота."
        if not store.get("delivery_template"):
            return "Настройте шаблон выдачи."
    if plugin in ("reminder", "support") and not store.get(plugin + "_interval"):
        return "Укажите время ожидания."
    if plugin == "reminder" and not store.get("reminder_template"):
        return "Настройте шаблон напоминания."
    if plugin == "payout":
        threshold = store.get("payout_threshold")
        if not threshold:
            return "Укажите минимальную сумму и валюту."
        if store.get("available:" + threshold["currency"]) is None:
            return "Нет подтверждённых локальных данных о доступной сумме в этой валюте."
    return ""


def plugin_state(store, plugin):
    if not store.enabled(plugin):
        return "🔴 Выключен"
    if store.get("sleep", False) and plugin in {"raise", "reminder", "support", "review"}:
        return "⏸ Пауза на время сна"
    reason = missing(store, plugin)
    if reason:
        return "⏸ Пауза. " + reason
    if plugin in {"reminder", "support"}:
        from .external_orders import allowed

        if not allowed(plugin):
            return "⏸ Отправка не разрешена в настройках VPS"
        if store.get("external_paused", False):
            return "⏸ Проверьте результат последнего запроса в FunPay"
        return "🟢 Включён · проверка заказов перед отправкой"
    if (
        plugin == "raise"
        and not store.get("raise_interval")
        and not any(item["active"] for item in store.get("raise_sections", {}).values())
    ):
        return "⏸ Нет доступных разделов"
    return "🟢 Включён · локальный режим"
