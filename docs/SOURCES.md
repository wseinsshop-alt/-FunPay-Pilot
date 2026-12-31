# Источники и лицензии

## FunPay Pilot 1.3.0

Проверка 31 декабря 2026 года.

- [Официальная спецификация FunPay API 0.4, OpenAPI 3.1](https://funpay.com/api/openapi). Сверены идентификация клиента, cookie, заголовок языка, паузы после ошибок, четыре метода API, теги Runner, имена чатов, страницы событий и примеры ответов. Схема относится к серверу `https://funpay.com/api`.
- [Веб-клиент FunPay](https://funpay.com/556/js/app.bundle.js) со страницы [funpay.com](https://funpay.com/). Сверены привязка переключателя к `.trade-lock-setting-box` и `data-user`, состояния `.megaswitch` и поля `csrf_token`, `userId`, `mode` запроса `POST /trade/tradeLockSettings`. Этот маршрут относится к сайту и может меняться независимо от API. Исходный код сайта в дистрибутив не включён.

## Предыдущие версии

Проверка 29 декабря 2026 года по HEAD основных веток. Ссылки закреплены за изученными коммитами. Сторонние боты и загрузчики плагинов не устанавливаются.

| Проект и коммит | Лицензия | Использование |
|---|---|---|
| [sidor0912/FunPayCardinal · a0bbcc15](https://github.com/sidor0912/FunPayCardinal/tree/a0bbcc150188f6ea1d84df723ab631f459cedd84) | Явное разрешение на перенос не найдено | Форматы аккаунта, заказов, чатов, тегов runner и курсора /api/events/get, сроки поднятия. Код не переносился. |
| [NightStrang6r/FunPayServer · 1761104f](https://github.com/NightStrang6r/FunPayServer/tree/1761104f2ef10bb7f65c91008f97b37cb0e0591e) | Apache 2.0 с Commons Clause | Сопоставление продаж и выдач, расписание. Код не переносился. |
| [funpayhub/funpayhub · 9194bbb5](https://github.com/funpayhub/funpayhub/tree/9194bbb5d558a4701fab57e100be1b4f91ced124) | Разрешение на перенос не подтверждено | Роутеры отзывов и поднятия. Самостоятельная реализация. |
| [funpayhub/funpaybotengine · b221e741](https://github.com/funpayhub/funpaybotengine/tree/b221e74139ceedaf8154bc3298fd51f6f9b651e0) | MIT, funpayhub и Qvvonk | Сверка DTO аккаунта, заказов, полей отзывов, поднятия и настройки tradeLockSettings. |
| [funpayhub/funpayparsers · fda082b7](https://github.com/funpayhub/funpayparsers/tree/fda082b7b71c2b258fab1c4e6c34a6e358b152e8) | MIT в pyproject.toml, Qvvonk | Структура профиля, рейтинга, заголовка заказа и настройки показа предложений. Собственная реализация. |
| [funpayhub/fph_plugins_repo · ac5f4bf5](https://github.com/funpayhub/fph_plugins_repo/tree/ac5f4bf5c3d4d05dc46fa735787064f90f6553db) | Явная лицензия не найдена | Проверен каталог плагинов. |
| [funpayhub/fph_chat_sync_plugin · 8147b2fe](https://github.com/funpayhub/fph_chat_sync_plugin/tree/8147b2fe6f9423e5f2b29173269dc418096709ec) | Явная лицензия не найдена | Просмотрен манифест синхронизации чатов. |
| [funpayhub/fph_autostars_plugin · aae40faa](https://github.com/funpayhub/fph_autostars_plugin/tree/aae40faa6d20b9ab2d588fa69ccd41cb19817b8b) | Явная лицензия не найдена | Просмотрен манифест выдачи. |
| [funpayhub/fph_demping_plugin · b6ab1059](https://github.com/funpayhub/fph_demping_plugin/tree/b6ab1059d2617b6f98900a30f582961b19553764) | Явная лицензия не найдена | Просмотрен манифест. В Pilot не включён. |
| [funpayhub/fph_exec_plugin · 75c0d629](https://github.com/funpayhub/fph_exec_plugin/tree/75c0d629e451f212343564574c8e0f1f5e44d1c7) | Явная лицензия не найдена | Просмотрен манифест. В Pilot не включён. |
| [Kewanmov/FunPay-Cardinal-Auto-Ticket · a91d9135](https://github.com/Kewanmov/FunPay-Cardinal-Auto-Ticket/tree/a91d913538fa1663999910b5e49f969ae94151f6) | MIT, © 2026 Kewanmov | Адаптированы форма и этапы отправки обращения в pilot/support.py. Только один подтверждённый заказ. |
| [yungspiderq/FPC-OrdersDashboard · e8033719](https://github.com/yungspiderq/FPC-OrdersDashboard/tree/e80337194ed6ac23e41e04361be5cf532e991dc7) | MIT, © 2026 yungspiderq | Адаптированы форматирование интервалов, шаблон заказа и логика контроля напоминаний в pilot/dashboard.py и pilot/plugins.py. |

[Каталог FunPayHub](https://github.com/orgs/funpayhub/repositories?q=props.repo_type%3Aplugin) просмотрен отдельно. Лицензия движка не распространяется автоматически на отдельные плагины.

Advanced Profile Stat 0.0.12 от @sidor0912 использован как функциональный ориентир по описанию и существующей интеграции Pilot. Исходный файл в текущем checkout отсутствовал, разрешение на копирование не подтверждено.

Для миграции, резервных копий и обращений также использованы собственные наработки Pilot из 0694667. Установщик учитывает оформление H1Reward владельца. Тексты MIT приведены в [THIRD_PARTY_NOTICES.txt](THIRD_PARTY_NOTICES.txt).

Методы [Telegram Bot API](https://core.telegram.org/bots/api) для оформления включают setMyName, setMyDescription, setMyProfilePhoto, getMyName, getMyDescription и getUserProfilePhotos.

Проверка 30 декабря 2026 года для 1.2.0 выполнена на указанных срезах. Для ленты использован описанный FunPayCardinal порядок сигналов runner и чтения страниц событий. Видимость предложений сверена с методом SetOffersHidden в FunPayBotEngine и разметкой настроек в FunPayParsers. Эти источники не гарантируют доступность конкретных полей спора или статуса обращения. При неподтверждённом формате Pilot останавливает зависимую операцию.
