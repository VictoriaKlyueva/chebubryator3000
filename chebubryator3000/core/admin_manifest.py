"""Манифест административных операций (FR-UI-018): для каждой операции — название, поля формы, опасность.

Манифест — данные, а не код. По нему интерфейс строит форму любой операции ядра (консоль управления), поэтому всё,
что умеет ядро, достижимо из интерфейса без правки кода страницы; тест сверяет манифест с таблицей операций
(``core/admin.py``): у каждой операции есть форма, у каждой формы — операция. Имена аргументов — те, что читают
функции таблицы. Значения-секреты уходят в форму полем пароля и назад не возвращаются (I-17).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from chebubryator3000.core.frameworks.presets import AGENCY_PRESETS, CONTROL_PRESETS
from chebubryator3000.core.gateway.providers import PROVIDERS

TYPES = ("str", "int", "float", "bool", "json", "text", "path", "select", "secret", "list")
PROVIDER_OPTIONS = tuple((spec_id, spec.title) for spec_id, spec in PROVIDERS.items())
ALIAS_OPTIONS = tuple((alias, alias) for alias in ("standard", "fast", "strong", "reasoner"))
AGENCY_OPTIONS = tuple((level, preset["title"]) for level, preset in AGENCY_PRESETS.items())
CONTROL_OPTIONS = tuple((level, preset["title"]) for level, preset in CONTROL_PRESETS.items())


@dataclass(frozen=True)
class Arg:
    name: str
    label: str
    type: str = "str"  # str | int | float | bool | json | text | path | select | secret | list
    required: bool = False
    default: Any = None
    hint: str = ""
    options: tuple[tuple[str, str], ...] = ()  # для select: (значение, название)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "label": self.label, "type": self.type, "required": self.required}
        if self.default not in (None, ""):
            out["default"] = self.default
        if self.hint:
            out["hint"] = self.hint
        if self.options:
            out["options"] = [{"value": value, "title": title} for value, title in self.options]
        return out


@dataclass(frozen=True)
class Op:
    title: str
    args: tuple[Arg, ...] = ()
    danger: bool = False  # необратимо или меняет поведение системы: интерфейс спрашивает подтверждение
    confirm: str = ""
    view: str = ""  # как показать результат: text | report | table | stdout | state
    restart: bool = False  # результат вступает в силу после перезапуска ядра


def a(name: str, label: str, type: str = "str", **kwargs: Any) -> Arg:
    return Arg(name, label, type, **kwargs)


SESSION = a("session_id", "Сессия", hint="Идентификатор сессии — список слева в диалоге")
INTERFACE = a("interface", "Канал интерфейса", hint="cli, web, telegram…; пусто — cli: от чьего имени идёт продолжение")
CWD = a("cwd", "Папка проекта", "path", default=".", hint="Папка на машине ядра")
ROOT = a("root", "Папка проекта", "path", default=".", hint="Папка на машине ядра")
LIMIT = a("limit", "Сколько записей", "int", default=50)
CONFIRM_REMOVE = "Действие необратимо. Продолжить?"
MEMORY_TYPES = (("about_user", "о владельце"), ("feedback", "обратная связь"), ("project", "о проекте"), ("reference", "справка"), ("episode", "эпизод"), ("playbook", "пункт playbook"))

DOMAINS: dict[str, str] = {
    "gateway": "Модель и шлюз",
    "core": "Ядро",
    "desktop": "Приложение",
    "doctor": "Диагностика",
    "automaton": "Эталонный автомат",
    "rule": "Правила разрешений",
    "decision": "Точки решений",
    "config": "Конфигурация",
    "budget": "Бюджеты",
    "secret": "Секреты коннекторов",
    "identity": "Субъекты и роли",
    "log": "Журнал ядра",
    "schedule": "Планировщик",
    "calendar": "Календари",
    "trigger": "Входящие события",
    "channels": "Каналы уведомлений",
    "memory": "Память",
    "skill": "Навыки",
    "mcp": "MCP-серверы",
    "plugin": "Расширения",
    "hook": "Хуки",
    "connector": "Коннекторы",
    "outbox": "Аутбокс",
    "framework": "Фреймворки",
    "profile": "Профили агентов",
    "procedure": "Процедуры",
    "openspec": "OpenSpec",
    "eval": "Оценка качества",
    "learning": "Цикл улучшения",
    "blueprint": "Готовность окружения",
    "sandbox": "Песочница",
    "workspace": "Рабочая область",
}

GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Ядро и модель", ("gateway", "core", "desktop", "doctor", "automaton", "config", "budget")),
    ("Безопасность", ("rule", "decision", "secret", "identity")),
    ("Ассистент", ("schedule", "calendar", "trigger", "channels", "memory", "outbox", "connector")),
    ("Расширения", ("framework", "profile", "skill", "mcp", "plugin", "hook")),
    ("Разработка", ("procedure", "openspec", "eval", "learning", "blueprint", "sandbox", "workspace", "log")),
)

MANIFEST: dict[str, dict[str, Op]] = {
    "gateway": {
        "describe": Op("Состояние шлюза и настройки"),
        "check": Op("Проверить адрес и ключ", (a("url", "Адрес API", hint="Пусто — сохранённый адрес"), a("key", "Ключ (кандидат)", "secret", hint="Проверить ключ до сохранения"), a("key_env", "Имя записи ключа", hint="Например OPENROUTER_API_KEY"))),
        "test": Op("Тестовый вызов модели", (a("alias", "Алиас", "select", default="standard", options=ALIAS_OPTIONS),)),
        "apply": Op("Применить настройки шлюза", (a("mode", "Режим", "select", default="direct", options=(("direct", "Напрямую к провайдеру"), ("litellm", "Через LiteLLM Proxy"))), a("provider", "Провайдер", "select", options=PROVIDER_OPTIONS), a("model", "Модель", hint="Имя модели у провайдера; пусто — модель по умолчанию"), a("strong_model", "Модель сложных задач", hint="Необязательно: алиасы strong и reasoner — синтез фреймворков и рассуждения; пусто — не менять"), a("base_url", "Адрес API", hint="Пусто — стандартный адрес провайдера; для своего — https://…/v1"), a("key", "Ключ провайдера", "secret", hint="Уйдёт только в ~/.chebubryator3000/gateway/.env; пусто — оставить сохранённый"), a("embed_provider", "Провайдер эмбеддингов", hint="Необязательно"), a("embed_model", "Модель эмбеддингов", hint="Необязательно: без неё память ищет по словам"), a("context_window", "Окно контекста", "int", hint="Пусто — как у провайдера"), a("max_output", "Лимит вывода", "int", hint="Пусто — 8192"), a("budget_day", "Дневной бюджет, $", "float", hint="0 — без лимита")), danger=True, confirm="Записать настройки? Новый адрес и модель возьмёт только перезапущенное ядро.", restart=True),
        "set_key": Op("Записать ключ", (a("name", "Имя записи", required=True, hint="Например OPENROUTER_API_KEY"), a("value", "Ключ", "secret", required=True)), danger=True, confirm="Записать ключ в .env шлюза?"),
        "remove_key": Op("Удалить ключ", (a("name", "Имя записи", required=True),), danger=True, confirm="Удалить ключ? Если ядро работает с этим ключом, модель перестанет отвечать."),
    },
    "channels": {
        "list": Op("Состояние канала Telegram"),
        "chats": Op("Чаты, откуда боту уже писали"),
        "set": Op("Задать получателя и включить канал", (a("chat_id", "Chat ID получателя", required=True, hint="Возьмите из «Чаты, откуда боту уже писали»; для канала — @имя_канала"), a("mirror", "Посылать туда каждое уведомление", "bool", default=True, hint="Ключ бота TELEGRAM_BOT_TOKEN запишите заранее в «Секреты коннекторов»"))),
        "test": Op("Отправить проверочное сообщение"),
    },
    "core": {
        "describe": Op("Сведения о ядре"),
        "restart": Op("Перезапустить ядро", danger=True, confirm="Перезапустить ядро? Открытые вкладки подключатся сами; идущие ходы будут прерваны и восстановлены."),
        "stop": Op("Остановить ядро", danger=True, confirm="Остановить ядро? Интерфейс перестанет отвечать до следующего запуска."),
        "daemon_log": Op("Хвост журнала демона", (a("lines", "Строк", "int", default=40),), view="text"),
    },
    "desktop": {
        "describe": Op("Что знает оболочка"),
        "open": Op("Открыть окно приложения"),
        "shortcut": Op("Создать ярлык", (a("desktop", "И на рабочем столе", "bool", default=False),)),
        "remove_shortcut": Op("Удалить ярлыки", (a("desktop", "И с рабочего стола", "bool", default=False),), danger=True, confirm="Удалить ярлыки?"),
    },
    "doctor": {"run": Op("Проверить установку", (a("network", "Проверять связь с моделью", "bool", default=True),), view="doctor")},
    "automaton": {"run": Op("Прогнать таблицу проверочных реплик", (a("cwd", "Папка сессии проверки", "path", default=""),), view="report")},
    "rule": {
        "list": Op("Правила", (a("active", "Только действующие", "bool", default=True),)),
        "add": Op("Добавить правило", (a("rule", "Правило (JSON)", "json", required=True, hint='Например {"effect":"deny","tools":["shell"],"title":"Без оболочки"}'), a("scope", "Область", "select", default="session", options=(("session", "сессия"), ("project", "проект"), ("system", "система"))), SESSION, a("project_id", "Проект")), danger=True, confirm="Добавить правило? Оно сразу меняет то, что разрешено агенту."),
        "remove": Op("Деактивировать правило", (a("rule_id", "Идентификатор правила", required=True),), danger=True, confirm=CONFIRM_REMOVE),
        "check": Op("Разрешила бы политика вызов", (SESSION, a("tool", "Инструмент", required=True), a("args", "Аргументы (JSON)", "json"))),
    },
    "secret": {
        "set": Op("Записать секрет коннектора", (a("name", "Имя", required=True), a("value", "Значение", "secret", required=True)), danger=True, confirm="Записать секрет? Значение хранится на хосте и не показывается."),
        "remove": Op("Удалить секрет", (a("name", "Имя", required=True),), danger=True, confirm=CONFIRM_REMOVE),
        "status": Op("Состояние хранилища"),
    },
    "config": {
        "get": Op("Показать конфигурацию"),
        "set": Op("Записать ключ", (a("key", "Ключ", required=True, hint="Точечный путь: sandbox.runtime, context.max_tokens…"), a("value", "Значение", required=True)), danger=True, confirm="Записать ключ конфигурации?", restart=True),
    },
    "log": {"tail": Op("Хвост журнала ядра", (a("lines", "Строк", "int", default=100),), view="text")},
    "mcp": {
        "describe": Op("Подключённые серверы"),
        "tools": Op("Инструменты серверов", (SESSION, CWD, a("only", "Только эти серверы", "list", hint="Имена серверов через запятую; пусто — все серверы сессии"))),
        "servers": Op("Серверы и их состояние", (SESSION, CWD)),
        "add": Op("Добавить сервер", (a("server", "Сервер (JSON)", "json", required=True, hint='{"name":"имя","transport":"stdio","command":"npx","args":["-y","пакет"]} или {"name":"имя","url":"https://…","headers":{"Authorization":"Bearer ${ИМЯ_СЕКРЕТА}"}}; "auth":"oauth" — вход через браузер'),), danger=True, confirm="Подключить MCP-сервер? Его инструменты станут доступны агенту в сессиях."),
        "remove": Op("Удалить сервер", (a("name", "Имя сервера", required=True),), danger=True, confirm=CONFIRM_REMOVE),
        "test": Op("Проверить подключение", (a("server", "Сервер (JSON); пусто — проверить сохранённый", "json"), a("name", "Имя сохранённого сервера"))),
        "login": Op("Войти через браузер (OAuth)", (a("name", "Имя сервера", required=True), a("browser", "Открыть браузер на машине ядра", "bool", default=True))),
        "logout": Op("Забыть вход", (a("name", "Имя сервера", required=True),), danger=True, confirm="Забыть ключи входа к серверу?"),
    },
    "plugin": {
        "list": Op("Расширения"),
        "inspect": Op("Что внутри (до установки)", (a("source", "Источник: файл, папка или архив", "path", required=True),)),
        "install": Op("Установить", (a("source", "Источник", "path", required=True), a("confirmed", "Я проверил(а) содержимое и доверяю", "bool", default=False)), danger=True, confirm="Установить расширение? Оно добавит навыки, серверы, хуки или фреймворки."),
        "uninstall": Op("Удалить", (a("name", "Имя", required=True),), danger=True, confirm=CONFIRM_REMOVE),
        "enable": Op("Включить или выключить", (a("name", "Имя", required=True), a("enabled", "Включён", "bool", default=True))),
        "convert": Op("Конвертировать определения другого харнесса", (a("source", "Источник", "path", required=True), a("target", "Куда", "path", required=True), a("name", "Имя расширения", required=True))),
    },
    "hook": {
        "list": Op("Хуки", (SESSION, CWD)),
        "approve_project": Op("Подтвердить хуки проекта по хэшу", (ROOT,), danger=True, confirm="Подтвердить хуки проекта? Решение принимает только человек."),
    },
    "schedule": {
        "add": Op("Задание: напоминание или запуск", (a("kind", "Вид", "select", default="notify", options=(("notify", "напоминание"), ("task", "запуск задачи"))), a("title", "Название"), a("cron", "Расписание cron", hint="Например 0 9 * * 1-5"), a("at", "Разово, время ISO", hint="Например 2026-12-31T09:00"), a("tz", "Часовой пояс", hint="Например Europe/Moscow"), a("misfire", "Если пропущено", "select", options=(("skip", "пропустить"), ("catch_up", "догнать"))), a("action", "Действие (JSON)", "json", hint='Для напоминания {"text":"…"}'))),
        "remove": Op("Удалить задание", (a("job_id", "Идентификатор", required=True),), danger=True, confirm=CONFIRM_REMOVE),
    },
    "calendar": {
        "status": Op("Календари"),
        "events": Op("События за период", (a("start", "С", required=True, hint="2026-12-04T00:00"), a("end", "По", required=True), a("calendars", "Календари через запятую")), view="events"),
        "write": Op("Записать событие", (a("action", "Действие", "select", default="create_event", options=(("create_event", "создать"), ("update_event", "изменить"), ("delete_event", "удалить"))), a("payload", "Событие (JSON)", "json", required=True, hint='{"title":"…","start":"…","end":"…"}'), a("calendar", "Календарь")), danger=True, confirm="Записать в календарь?"),
        "refresh": Op("Обновить подписку", (a("name", "Календарь", required=True),)),
    },
    "trigger": {
        "rules": Op("Правила входящих событий"),
        "list": Op("События", (a("source", "Источник"), LIMIT)),
        "status": Op("Состояние источников"),
        "poll": Op("Опросить источник", (a("source", "Источник", required=True),)),
    },
    "eval": {
        "run": Op("Прогнать набор сценариев", (a("dataset", "Набор", required=True, hint="builtin:assistant — встроенный (перечень — в «Встроенные наборы») или путь к YAML"), a("reruns", "Повторов", "int"), a("variants", "Варианты (JSON)", "json"), a("only", "Только эти задачи", "json", hint="Список идентификаторов; пусто — весь набор")), view="report"),
        "builtin": Op("Встроенные наборы сценариев"),
        "list": Op("Отчёты", (LIMIT,)),
        "show": Op("Отчёт", (a("report_id", "Идентификатор отчёта", required=True),), view="report"),
        "compare": Op("Сравнить два отчёта", (a("first", "Первый", required=True), a("second", "Второй", required=True)), view="report"),
        "from_traces": Op("Черновик набора из журналов задач", (a("task_ids", "Идентификаторы задач (JSON-список)", "json", required=True), a("name", "Имя набора", default="from-traces"))),
    },
    "learning": {
        "distill": Op("Извлечь процедуру из журналов задач в навык", (a("task_ids", "Идентификаторы задач (JSON-список)", "json", required=True),)),
        "propose": Op("Предложить правку по нерешённым задачам оценки", (a("report_id", "Отчёт оценки", required=True), a("dataset", "Набор", hint="Нужен, если отчёт не по встроенному набору: путь к YAML или builtin:имя"), a("base", "Фреймворк для правки", hint="Пусто — отдельный фреймворк; иначе новая версия указанного"))),
        "list": Op("Предложения", (LIMIT,)),
        "show": Op("Предложение с текстом навыка и отчётом", (a("proposal_id", "Идентификатор предложения", required=True),)),
        "evaluate": Op("Оценить предложение на контрольной части", (a("proposal_id", "Идентификатор предложения", required=True), a("dataset", "Набор", hint="Пусто — набор предложения или builtin:assistant"), a("reruns", "Повторов", "int", default=3)), danger=True, confirm="Прогнать оценку? Это вызовы модели: база и кандидат с пробной установкой предложения.", view="report"),
        "apply": Op("Применить прошедшее оценку предложение", (a("proposal_id", "Идентификатор предложения", required=True), a("scope", "Куда поставить", "select", options=(("", "Только активировать — поставить потом"), ("system", "Система"), ("project", "Проект"), ("session", "Сессия"))), a("scope_ref", "Проект или сессия")), danger=True, confirm="Активировать фреймворк предложения? Только после пройденной оценки.", restart=False),
        "reject": Op("Отклонить предложение", (a("proposal_id", "Идентификатор предложения", required=True),)),
    },
    "blueprint": {
        "show": Op("Blueprint проекта", (ROOT,)),
        "check": Op("Проверить готовность окружения", (ROOT,), view="steps"),
        "maintain": Op("Обновить окружение командой maintenance", (ROOT,), danger=True, confirm="Запустить maintenance проекта в песочнице?"),
        "knowledge": Op("Что ядро знает о проекте", (ROOT,)),
    },
    "decision": {
        "list": Op("Точки и их решатели"),
        "bind": Op("Назначить решателя", (a("point", "Точка", required=True), a("decider", "Решатель", "select", required=True, options=(("code", "код"), ("model", "модель"), ("human", "человек"))), a("scope", "Область", "select", default="system", options=(("system", "система"), ("project", "проект"), ("session", "сессия"))), a("eval_report", "Отчёт оценки", hint="Обязателен, если решателем становится модель")), danger=True, confirm="Сдвинуть границу «код — модель»? Границу двигает только человек."),
        "unbind": Op("Снять привязку", (a("point", "Точка", required=True), a("scope", "Область", "select", default="session", options=(("session", "сессия"), ("project", "проект"), ("system", "система")))), danger=True, confirm="Снять привязку точки?"),
    },
    "sandbox": {
        "status": Op("Песочница: рантайм и доступность"),
        "history": Op("Исполненные команды", (a("run_id", "Ход"), a("task_id", "Задача"), LIMIT)),
        "run": Op("Выполнить команду в песочнице", (a("command", "Команда", "text", required=True), a("timeout_s", "Лимит, с", "float", default=60), CWD, SESSION), danger=True, confirm="Выполнить команду в песочнице?", view="stdout"),
        "build": Op("Собрать образ песочницы", danger=True, confirm="Собрать образ? Это займёт время и скачает базовый образ."),
    },
    "memory": {
        "list": Op("Записи", (LIMIT, a("namespace", "Область", "select", options=(("personal", "личная"), ("project", "проект"), ("task", "задача"))), a("type", "Тип записи", "select", options=MEMORY_TYPES), a("include_inactive", "И неактивные", "bool", default=False))),
        "search": Op("Найти", (a("query", "Запрос", required=True), a("limit", "Сколько", "int", default=5))),
        "save": Op("Записать в память", (a("content", "Текст", "text", required=True), a("type", "Тип", "select", default="feedback", options=MEMORY_TYPES), a("namespace", "Область", "select", default="personal", options=(("personal", "личная"), ("project", "проект"))))),
        "forget": Op("Забыть запись", (a("record_id", "Идентификатор записи", required=True), a("reason", "Причина")), danger=True, confirm=CONFIRM_REMOVE),
        "stats": Op("Статистика"),
        "consolidate": Op("Укрупнить и почистить память", (SESSION,), danger=True, confirm="Пересобрать память? Записи укрупнятся, повторы уйдут."),
    },
    "skill": {"list": Op("Навыки")},
    "procedure": {
        "list": Op("Запуски процедур", (a("status", "Статус"), a("task_id", "Задача"), SESSION)),
        "steps": Op("Шаги экземпляра", (a("run_id", "Запуск", required=True),)),
        "get": Op("Экземпляр", (a("run_id", "Запуск", required=True),)),
        "cancel": Op("Отменить процедуру", (a("run_id", "Запуск", required=True),), danger=True, confirm="Отменить процедуру?"),
        "resume": Op("Продолжить ожидавшую человека", (a("run_id", "Запуск", required=True), INTERFACE), danger=True, confirm="Продолжить процедуру?"),
        "run_task": Op("Запустить процедуру задачи", (a("task_id", "Задача", required=True), a("session_id", "Сессия", required=True), a("inputs", "Входы (JSON)", "json"), ROOT, INTERFACE)),
    },
    "openspec": {
        "validate": Op("Проверить изменение", (a("name", "Изменение", required=True), CWD, a("strict", "Строго", "bool", default=True))),
        "index": Op("Индексировать: задачи ↔ требования", (a("name", "Изменение", required=True), CWD, a("project_id", "Проект"))),
        "trace": Op("След: требование → задача → ход → гейт", (a("name", "Изменение", required=True), CWD)),
        "sync_tasks": Op("Создать задачи по изменению", (a("name", "Изменение", required=True), a("session_id", "Сессия", required=True), CWD, a("project_id", "Проект"), a("parent_id", "Родительская задача"), a("kind", "Вид задачи", default="openspec.task")), danger=True, confirm="Создать задачи репозитория по изменению?"),
        "resync": Op("Пересинхронизировать после правки требований", (a("name", "Изменение", required=True), a("session_id", "Сессия", required=True), CWD, a("project_id", "Проект")), danger=True, confirm="Пересинхронизировать задачи?"),
        "complete": Op("Все ли задачи завершены", (a("name", "Изменение", required=True), CWD)),
        "tick": Op("Отметить пункт задачи", (a("name", "Изменение", required=True), a("item_id", "Пункт", required=True), CWD, a("verified_by", "Кто проверил", "select", default="human", options=(("human", "человек"), ("code", "код"))))),
        "archive": Op("Заархивировать изменение", (a("name", "Изменение", required=True), CWD, a("reason", "Причина")), danger=True, confirm="Заархивировать изменение?"),
    },
    "outbox": {
        "list": Op("Очередь", (a("status", "Статус"), a("connector", "Коннектор"), SESSION, a("task_id", "Задача"), a("limit", "Сколько", "int", default=100))),
        "deliver": Op("Отправить (пройдя гейт)", (a("item_id", "Запись", required=True),), danger=True, confirm="Отправить запись во внешнюю систему?"),
        "retry": Op("Повторить отправку", (a("item_id", "Запись", required=True),)),
        "cancel": Op("Отменить отправку", (a("item_id", "Запись", required=True),), danger=True, confirm="Отменить отправку?"),
        "flush": Op("Отправить всё готовое", danger=True, confirm="Отправить все готовые записи?"),
    },
    "profile": {
        "list": Op("Профили"),
        "get": Op("Профиль", (a("name", "Имя", required=True),)),
        "load": Op("Зарегистрировать из папки или файла", (a("source", "Источник", "path", required=True),)),
        "remove": Op("Удалить", (a("name", "Имя", required=True),), danger=True, confirm=CONFIRM_REMOVE),
    },
    "framework": {
        "register": Op("Зарегистрировать манифест или бандл", (a("source", "Источник: файл, папка или архив", "path", required=True),)),
        "create": Op("Создать фреймворк", (a("manifest", "Манифест", "json", required=True, hint="id (строчные латиница и дефисы), name, version (1.0.0), description, allowed_scopes, rules, roles, task_kinds, procedures…"), a("agency", "Пресет агентности", "select", options=AGENCY_OPTIONS, hint="Заполняет раздел agency, где он не задан явно"), a("control", "Пресет контроля", "select", options=CONTROL_OPTIONS, hint="Заполняет раздел control, где он не задан явно"))),
        "synthesize": Op("Черновик по описанию процесса", (a("description", "Описание процесса", "text", required=True, hint="Например: работаем через feature-ветки с ревью и тестами"),)),
        "validate": Op("Проверить схему и семантику", (a("framework_id", "Фреймворк", required=True), a("version", "Версия")), view="list"),
        "versions": Op("Версии", (a("framework_id", "Фреймворк", required=True),)),
        "trust": Op("Сводка доверия: что просит", (a("framework_id", "Фреймворк", required=True), a("version", "Версия"))),
        "manifest": Op("Манифест", (a("framework_id", "Фреймворк", required=True), a("version", "Версия"))),
        "explain": Op("Действующий набор сессии", (a("session_id", "Сессия", required=True),)),
        "mast": Op("Чек-лист отказов MAST", (a("framework_id", "Фреймворк", required=True), a("version", "Версия")), view="mast"),
        "installations": Op("Установки", (a("scope", "Область", "select", options=(("session", "сессия"), ("project", "проект"), ("system", "система"))), a("scope_ref", "Сессия или проект"), a("framework_id", "Фреймворк"))),
        "deactivate": Op("Деактивировать", (a("framework_id", "Фреймворк", required=True),), danger=True, confirm="Деактивировать фреймворк?"),
        "archive": Op("В архив (гасит установки)", (a("framework_id", "Фреймворк", required=True),), danger=True, confirm="Заархивировать фреймворк?"),
        "rollback": Op("Откатить к версии", (a("framework_id", "Фреймворк", required=True), a("version", "Версия", required=True)), danger=True, confirm="Откатить фреймворк к прежней версии?"),
    },
    "budget": {
        "status": Op("Лимиты и расход"),
        "set": Op("Задать лимиты области", (a("scope", "Область", "select", default="owner", options=(("owner", "владелец"), ("project", "проект"), ("task", "задача"), ("run", "ход"))), a("ref", "Проект или задача", hint="Для project и task"), a("limits", "Лимиты (JSON)", "json", required=True, hint='{"money":5,"tokens":2000000,"period":"day"}')), danger=True, confirm="Изменить лимиты расходов?"),
    },
    "connector": {"names": Op("Коннекторы")},
    "identity": {
        "whoami": Op("Кто я"),
        "list": Op("Субъекты", (a("kind", "Вид", "select", options=(("human", "человек"), ("agent", "агент"), ("service", "служба"))),)),
        "roles": Op("Роли проекта", (a("project_id", "Проект"),)),
    },
    "workspace": {
        "detect": Op("Что за папка", (ROOT,)),
        "snapshots": Op("Снимки", (a("task_id", "Задача"), ROOT)),
        "locks": Op("Блокировки", (ROOT,)),
    },
}


def manifest() -> list[dict[str, Any]]:
    """Манифест для интерфейса: группы → домены → операции с полями форм."""
    known = [name for _title, names in GROUPS for name in names]
    rest = [name for name in DOMAINS if name not in known]
    groups = [(title, names) for title, names in GROUPS] + ([("Прочее", tuple(rest))] if rest else [])
    return [
        {
            "title": title,
            "domains": [
                {
                    "id": domain,
                    "title": DOMAINS.get(domain, domain),
                    "operations": [
                        {
                            "name": name,
                            "title": spec.title,
                            "args": [arg.to_dict() for arg in spec.args],
                            "danger": spec.danger,
                            "confirm": spec.confirm,
                            "view": spec.view,
                            "restart": spec.restart,
                        }
                        for name, spec in MANIFEST.get(domain, {}).items()
                    ],
                }
                for domain in names
            ],
        }
        for title, names in groups
    ]


def gaps(table: dict[str, dict[str, Any]]) -> dict[str, list[str]]:
    """Расхождения манифеста с таблицей операций: операции без формы и формы без операции — их не должно быть."""
    missing = sorted(f"{domain}.{operation}" for domain, ops in table.items() for operation in ops if operation not in MANIFEST.get(domain, {}))
    stale = sorted(f"{domain}.{operation}" for domain, ops in MANIFEST.items() for operation in ops if operation not in table.get(domain, {}))
    return {"missing": missing, "stale": stale}


__all__ = ["DOMAINS", "GROUPS", "MANIFEST", "PROVIDER_OPTIONS", "TYPES", "Arg", "Op", "gaps", "manifest"]
