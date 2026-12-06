"""Административные команды ``chebubryator3000``: правила, секреты, фреймворки, профили, плагины, MCP, хуки, расписание,
календари, триггеры, оценка, blueprint, решения, песочница, память, процедуры, OpenSpec, аутбокс, бюджеты, конфигурация.

Все они — объявления: путь команды,help, параметры и один вызов контракта ядра (``CoreApi``/``RemoteCore``)."""

from __future__ import annotations

import json
from collections.abc import Callable
import argparse
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from chebubryator3000.cli.commands import Render, history, pretty, rows
from chebubryator3000.cli.render import money, num, short, table, when

Spec = tuple[tuple[str, ...], dict[str, Any]]


def o(*flags: str, **kwargs: Any) -> Spec:
    """Параметр argparse: ``o("--limit", type=int, default=50)`` или позиционный ``o("id")``."""
    return flags, kwargs


def pick(*names: str, **rename: str) -> Callable[[Any], dict[str, Any]]:
    """Аргументы операции из разобранной команды по именам атрибутов; пустые опускаются.
    ``ключ="имя"`` переименовывает: ``pick(session_id="session")`` → ``{"session_id": ns.session}``."""

    def build(ns: Any) -> dict[str, Any]:
        args = {name: getattr(ns, name) for name in names if getattr(ns, name, None) not in (None, "", [])}
        args.update({key: getattr(ns, source) for key, source in rename.items() if getattr(ns, source, None) not in (None, "", [])})
        return args

    return build


@dataclass
class Call:
    path: tuple[str, ...]
    help: str
    call: str  # kind:target: «api:frameworks», «admin:rule:add», «cmd:name» — функция в main
    options: tuple[Spec, ...] = ()
    args: Callable[[Any], dict[str, Any]] = field(default=lambda ns: {})
    render: Render | None = None


def _state(row: Any) -> str:
    return f"{row.get('id')}: {row.get('status')}" if isinstance(row, dict) else str(row)


def _table(columns: list[tuple[str, str]], *, width: int = 50) -> Render:
    base = rows(columns, width=width)
    return lambda value: base(value.get("items", value) if isinstance(value, dict) and "items" in value else value)


def _events(value: Any) -> str:
    items = value if isinstance(value, list) else []
    return table([{"когда": when(item.get("start") or item.get("starts_at") or item.get("created_at")), "название": item.get("title") or item.get("summary") or "", "календарь": item.get("calendar") or ""} for item in items], [("когда", "когда"), ("название", "название"), ("календарь", "календарь")], width=60)


def _agenda(ns: Any) -> dict[str, Any]:
    start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    return {"start": start.isoformat(), "end": (start + timedelta(days=int(ns.days))).isoformat(), "calendars": ns.calendars or None}


def _schedule_add(ns: Any) -> dict[str, Any]:
    action = json.loads(ns.action) if ns.action else {"text": ns.text}
    return {"kind": ns.kind, "title": ns.title, "cron": ns.cron, "at": ns.at, "tz": ns.tz, "action": action}


def _stdout(value: Any) -> str:
    if isinstance(value, dict) and "stdout" in value:
        return "\n".join(part for part in [value.get("stdout", "").rstrip(), value.get("stderr", "").rstrip()] if part) + f"\n— код {value.get('exit_code')}" + (" · таймаут" if value.get("timed_out") else "")
    return pretty(value)


def _report(value: Any) -> str:
    return str(value.get("text") or "") if isinstance(value, dict) and "text" in value else pretty(value)


def _frameworks(value: Any) -> str:
    return table([{"фреймворк": row.get("name"), "версия": row.get("current_version"), "статус": row.get("status"), "активен": "да" if row.get("active") else "нет", "установлен": "да" if row.get("installed") else "нет", "в сессии": "да" if row.get("effective") else ""} for row in value], [("фреймворк", "фреймворк"), ("версия", "версия"), ("статус", "статус"), ("активен", "активен"), ("установлен", "установлен"), ("в сессии", "в сессии")])


def _mast(value: Any) -> str:
    """Чек-лист отказов MAST (FR-TEAM-010): по процедурам — 14 режимов; отмечены только риски и действующие механизмы."""
    lines = [f"{value.get('framework')}: рисков — {value.get('risks')}"]
    for item in value.get("procedures") or []:
        lines.append(f"  {item['procedure']} ({'командная' if item.get('team') else 'одиночная'}): рисков — {item['risks']}")
        for mode in item["modes"]:
            if mode["status"] != "na":
                lines.append(f"    {'✗' if mode['status'] == 'risk' else '✓'} [{mode['category']}] {mode['mode']}: {mode['detail']}")
    return "\n".join(lines)


def _outbox(value: Any) -> str:
    return table([{"id": row.get("id"), "коннектор": row.get("connector"), "действие": row.get("action"), "статус": row.get("status"), "создано": when(row.get("created_at"))} for row in value], [("id", "id"), ("коннектор", "коннектор"), ("действие", "действие"), ("статус", "статус"), ("создано", "создано")])


def _jobs(value: Any) -> str:
    return table([{"id": row.get("id"), "вид": row.get("kind"), "название": row.get("title"), "расписание": row.get("cron") or when(row.get("at")), "следующий": when(row.get("next_run")), "включено": "да" if row.get("enabled", True) else "нет"} for row in value], [("id", "id"), ("вид", "вид"), ("название", "название"), ("расписание", "расписание"), ("следующий", "следующий"), ("включено", "включено")])


def _spans(value: Any) -> str:
    items = value if isinstance(value, list) else []
    return table([{"trace": str(item.get("trace_id"))[:26], "спан": short(item.get("name"), 46), "мс": num(round(item.get("duration_ms") or 0)), "стоимость": money(item.get("cost")), "статус": str(item.get("status") or "")} for item in items], [("trace", "trace"), ("спан", "спан"), ("мс", "мс"), ("стоимость", "стоимость"), ("статус", "статус")]) if items else "(пусто)"


def _trace_view(value: Any) -> str:
    """Трасса для чтения (FR-OBS-004): привязка к сессии, ходу и задаче; дерево спанов со временем и стоимостью;
    ниже — события журнала: ввод и вывод модели и инструментов."""
    task = value.get("task") or {}
    unknown = int(value.get("cost_unknown") or 0)
    head = f"трасса {value.get('trace_id')} · {float(value.get('duration_ms') or 0):.0f} мс · {money(value.get('cost'))} у.е." + (f" (у {unknown} вызовов стоимость неизвестна)" if unknown else "")
    link = " · ".join(part for part in [f"сессия {value.get('session_id')}" if value.get("session_id") else "", f"ход {value.get('run_id')}" if value.get("run_id") else "", f"задача {task.get('id')} «{task.get('title')}» — {task.get('status')}" if task else ""] if part)
    return "\n".join([head, link, "", value.get("tree") or "(спанов нет)", "", "События журнала:", history(value.get("events") or [])])


def _logs(value: Any) -> str:
    return "\n".join(short(line, 220) for line in value) if value else "(пусто)"


CALLS: list[Call] = [
    Call(("framework", "list"), "фреймворки: встроенные и установленные", "api:frameworks", (o("--session", help="сессия, для которой показать действующий набор"),), pick(session_id="session"), _frameworks),
    Call(("framework", "show"), "манифест фреймворка", "admin:framework:manifest", (o("framework_id"),), pick("framework_id"), pretty),
    Call(("framework", "install"), "установить фреймворк в область (по умолчанию — сессия)", "api:install_framework", (o("framework_id"), o("--session", help="идентификатор сессии"), o("--project", help="идентификатор проекта"), o("--system", action="store_true"), o("--params", help="JSON параметров")), lambda ns: {"framework_id": ns.framework_id, "scope": "project" if ns.project else "system" if ns.system else "session", "scope_ref": ns.project or ns.session or "", "params": json.loads(ns.params) if ns.params else None}, lambda item: f"установлен {item.get('framework_id')} {item.get('version')} · {item.get('installation_id')}"),
    Call(("framework", "uninstall"), "снять установку", "api:uninstall_framework", (o("installation_id"),), pick("installation_id"), lambda value: "снято"),
    Call(("framework", "activate"), "активировать (подтверждение доверия — человеком)", "api:activate_framework", (o("framework_id"),), pick("framework_id"), lambda row: f"{row.get('id')} {row.get('current_version')}: {row.get('status')}"),
    Call(("framework", "register"), "зарегистрировать манифест или бандл (файл, папка, архив)", "admin:framework:register", (o("source"),), pick("source"), lambda row: f"{row.get('id')} {row.get('current_version')}: {row.get('status')} — проверьте framework validate и активируйте"),
    Call(("framework", "validate"), "проверить схему и семантику", "admin:framework:validate", (o("framework_id"), o("--version")), pick("framework_id", "version"), lambda items: "\n".join(items) or "нарушений нет"),
    Call(("framework", "mast"), "чек-лист отказов мультиагентных систем по процедурам фреймворка (14 режимов MAST)", "admin:framework:mast", (o("framework_id"), o("--version")), pick("framework_id", "version"), _mast),
    Call(("framework", "trust"), "сводка доверия: что фреймворк просит", "admin:framework:trust", (o("framework_id"), o("--version")), pick("framework_id", "version"), pretty),
    Call(("framework", "explain"), "действующий набор сессии: версии, правила, потолки", "admin:framework:explain", (o("session_id"),), pick("session_id"), pretty),
    Call(("framework", "deactivate"), "деактивировать", "admin:framework:deactivate", (o("framework_id"),), pick("framework_id"), lambda row: f"{row.get('id')}: {row.get('status')}"),
    Call(("framework", "archive"), "в архив (гасит установки)", "admin:framework:archive", (o("framework_id"),), pick("framework_id"), lambda row: f"{row.get('id')}: {row.get('status')}"),
    Call(("framework", "rollback"), "откатить к версии", "admin:framework:rollback", (o("framework_id"), o("version")), pick("framework_id", "version"), lambda row: f"{row.get('id')}: {row.get('current_version')}"),
    Call(("profile", "list"), "профили агентов", "admin:profile:list", (), lambda ns: {}, _table([("id", "профиль"), ("name", "имя"), ("description", "описание")], width=60)),
    Call(("profile", "show"), "профиль целиком", "admin:profile:get", (o("name"),), pick("name"), pretty),
    Call(("profile", "register"), "зарегистрировать профиль из папки или файла", "admin:profile:load", (o("source"),), pick("source"), lambda row: f"профиль {row.get('id') or row.get('name')} зарегистрирован"),
    Call(("profile", "remove"), "удалить профиль", "admin:profile:remove", (o("name"),), pick("name"), lambda value: "удалён"),
    Call(("project", "list"), "проекты и доверие", "api:projects", (), lambda ns: {}, _table([("id", "id"), ("name", "проект"), ("path", "папка"), ("trusted", "доверие")])),
    Call(("project", "trust"), "доверять папке проекта: включить её инструкции, навыки, хуки и MCP", "api:trust_project", (o("root", nargs="?", default=""),), lambda ns: {"root": ns.root or ".", "trusted": True}, lambda row: f"доверие выдано: {row.get('path')}"),
    Call(("project", "untrust"), "снять доверие", "api:trust_project", (o("root", nargs="?", default=""),), lambda ns: {"root": ns.root or ".", "trusted": False}, lambda row: f"доверие снято: {row.get('path')}"),
    Call(("rules", "list"), "действующие правила сессии", "api:rules", (o("--session", help="сессия"), o("--tool", help="фильтр по инструменту")), pick("tool", session_id="session"), rows([("effect", "эффект"), ("tools", "инструменты"), ("source", "источник"), ("title", "название"), ("priority", "приоритет")])),
    Call(("rules", "check"), "разрешила бы политика вызов инструмента (без модели и без журнала)", "admin:rule:check", (o("tool"), o("--session", help="сессия"), o("--args", help="JSON аргументов")), lambda ns: {"session_id": ns.session, "tool": ns.tool, "args": json.loads(ns.args) if ns.args else {}}, pretty),
    Call(("rules", "add"), "добавить правило (JSON манифестного вида)", "admin:rule:add", (o("rule", help="JSON правила или путь к файлу"), o("--scope", default="session", help="session | project | system"), o("--session", help="сессия"), o("--project", help="проект")), lambda ns: {"rule": _file(ns.rule), "scope": ns.scope, "session_id": ns.session, "project_id": ns.project}, lambda row: f"правило {row.get('id')} «{row.get('title')}» · {row.get('effect')}"),
    Call(("rules", "remove"), "деактивировать правило", "admin:rule:remove", (o("rule_id"),), pick("rule_id"), lambda row: f"правило {row.get('id')} деактивировано"),
    Call(("secrets", "list"), "имена секретов (значения не показываются)", "api:secrets", (), lambda ns: {}, lambda names: "\n".join(names) or "(секретов нет)"),
    Call(("secrets", "set"), "записать секрет коннектора; без --value спрашивает скрыто", "cmd:secret_set"),
    Call(("secrets", "remove"), "удалить секрет", "admin:secret:remove", (o("name"),), pick("name"), lambda value: "удалён" if value.get("removed") else "не найден"),
    Call(("secrets", "status"), "хранилище секретов: шифрование, файл", "admin:secret:status", (), lambda ns: {}, pretty),
    Call(("mcp", "list"), "подключённые MCP-серверы", "admin:mcp:describe", (), lambda ns: {}, pretty),
    Call(("mcp", "tools"), "инструменты MCP-серверов сессии", "admin:mcp:tools", (o("--session", help="сессия (проект — по её папке)"), o("--cwd", help="папка проекта, если сессии нет")), pick(session_id="session", cwd="cwd"), lambda items: "\n".join(sorted(str(item.get("name")) for item in items)) or "(нет инструментов)"),
    Call(("plugin", "list"), "расширения", "admin:plugin:list", (), lambda ns: {}, _table([("id", "id"), ("version", "версия"), ("enabled", "включён"), ("description", "описание")], width=60)),
    Call(("plugin", "inspect"), "сводка содержимого до установки", "admin:plugin:inspect", (o("source"),), pick("source"), pretty),
    Call(("plugin", "install"), "установить расширение после проверки доверия (--yes — подтверждено)", "admin:plugin:install", (o("source"), o("--yes", action="store_true")), lambda ns: {"source": ns.source, "confirmed": ns.yes}, lambda row: f"установлено: {row.get('id')} {row.get('version')}"),
    Call(("plugin", "uninstall"), "удалить расширение", "admin:plugin:uninstall", (o("name"),), pick("name"), lambda value: "удалено"),
    Call(("plugin", "enable"), "включить или выключить (--off)", "admin:plugin:enable", (o("name"), o("--off", action="store_true")), lambda ns: {"name": ns.name, "enabled": not ns.off}, lambda row: f"{row.get('id')}: {'включён' if row.get('enabled') else 'выключен'}"),
    Call(("plugin", "convert"), "конвертировать определения другого харнесса в расширение chebubryator3000", "admin:plugin:convert", (o("source"), o("target"), o("--name", required=True)), lambda ns: {"source": ns.source, "target": ns.target, "name": ns.name}, pretty),
    Call(("hooks", "list"), "хуки сессии (в недоверенной папке проектные не действуют)", "admin:hook:list", (o("--session", help="сессия"), o("--cwd", help="папка проекта")), pick(session_id="session", cwd="cwd"), lambda items: table([{"событие": str(item.get("event") or item.get("name") or "?"), "matcher": str(item.get("matcher") or ""), "команда": short(item.get("command") or item.get("command_template") or "", 70), "источник": str(item.get("source") or "")} for item in items], [("событие", "событие"), ("matcher", "matcher"), ("команда", "команда"), ("источник", "источник")]) if items else "(хуков нет)"),
    Call(("hooks", "approve"), "подтвердить хуки проекта по хэшу (решение человека)", "admin:hook:approve_project", (o("root", nargs="?", default=""),), lambda ns: {"root": ns.root or "."}, lambda value: f"хуки проекта подтверждены · {value.get('hash')}"),
    Call(("schedule", "list"), "задания планировщика", "api:jobs", (o("--all", action="store_true"),), lambda ns: {"only_enabled": not ns.all}, _jobs),
    Call(("schedule", "add"), "задание: напоминание (--text) или запуск; cron или --at", "admin:schedule:add", (o("--kind", default="notify", help="notify | task"), o("--title"), o("--cron"), o("--at"), o("--tz"), o("--text", help="текст напоминания"), o("--action", help="JSON действия (заменяет --text)")), _schedule_add, lambda row: f"задание {row.get('id')} · следующий запуск {when(row.get('next_run')) or '—'}"),
    Call(("schedule", "remove"), "удалить задание", "admin:schedule:remove", (o("job_id"),), pick("job_id"), lambda row: f"задание {row.get('id')} удалено"),
    Call(("schedule", "run"), "запустить задание сейчас", "api:run_job", (o("job_id"),), pick("job_id"), lambda value: f"запущено: {value.get('id')}"),
    Call(("schedule", "enable"), "включить задание", "api:set_job_enabled", (o("job_id"),), lambda ns: {"job_id": ns.job_id, "enabled": True}, lambda row: f"{row.get('id')}: {'включено' if row.get('enabled', True) else 'выключено'}"),
    Call(("schedule", "disable"), "выключить задание", "api:set_job_enabled", (o("job_id"),), lambda ns: {"job_id": ns.job_id, "enabled": False}, lambda row: f"{row.get('id')}: {'включено' if row.get('enabled', True) else 'выключено'}"),
    Call(("calendar", "status"), "календари", "admin:calendar:status", (), lambda ns: {}, pretty),
    Call(("calendar", "agenda"), "события на N дней вперёд", "admin:calendar:events", (o("--days", type=int, default=7), o("--calendars", help="имена через запятую")), _agenda, _events),
    Call(("calendar", "refresh"), "обновить подписку", "admin:calendar:refresh", (o("name"),), pick("name"), lambda value: f"обновлено событий: {value}"),
    Call(("trigger", "list"), "входящие события внешних систем", "admin:trigger:list", (o("--source"), o("--limit", type=int, default=50)), pick("source", "limit"), lambda items: table([{"id": str(item.get("id") or "?"), "источник": str(item.get("source") or "?"), "вид": str(item.get("kind") or item.get("event") or "?"), "создано": when(item.get("created_at") or item.get("received_at"))} for item in items], [("id", "id"), ("источник", "источник"), ("вид", "вид"), ("создано", "создано")]) if items else "(событий нет)"),
    Call(("trigger", "rules"), "правила входящих событий (connectors.<источник>.inbound)", "admin:trigger:rules", (), lambda ns: {}, pretty),
    Call(("trigger", "status"), "состояние источников", "admin:trigger:status", (), lambda ns: {}, pretty),
    Call(("trigger", "poll"), "опросить источник вручную", "admin:trigger:poll", (o("source"),), pick("source"), lambda value: f"новых событий: {value}"),
    Call(("eval", "run"), "прогнать набор сценариев (отчёт сохраняется)", "admin:eval:run", (o("dataset", help="builtin:assistant — встроенный набор или путь к YAML"), o("--reruns", type=int), o("--variants", help="JSON вариантов"), o("--only", help="идентификаторы задач через запятую")), lambda ns: {"dataset": ns.dataset, "reruns": ns.reruns, "variants": json.loads(ns.variants) if ns.variants else None, "only": [name.strip() for name in ns.only.split(",")] if ns.only else None}, _report),
    Call(("eval", "builtin"), "встроенные наборы сценариев", "admin:eval:builtin", (), lambda ns: {}, lambda items: table([{"набор": str(item.get("name")), "трек": str(item.get("track")), "задач": item.get("cases"), "терминальных": item.get("terminal"), "контрольная часть": item.get("holdout")} for item in items], [("набор", "набор"), ("трек", "трек"), ("задач", "задач"), ("терминальных", "терминальных"), ("контрольная часть", "контрольная часть")]) if items else "(встроенных наборов нет)"),
    Call(("eval", "compare"), "сравнить два отчёта (парный бутстрэп)", "admin:eval:compare", (o("first"), o("second")), pick("first", "second"), _report),
    Call(("eval", "from-traces"), "черновик набора из журналов задач", "admin:eval:from_traces", (o("task_ids", nargs="+"), o("--name", default="from-traces")), lambda ns: {"task_ids": ns.task_ids, "name": ns.name}, lambda value: str(value.get("yaml") or "")),
    Call(("eval", "list"), "отчёты оценки", "admin:eval:list", (o("--limit", type=int, default=50),), pick("limit"), lambda items: table([{"id": str(item.get("id")), "набор": str(item.get("dataset") or item.get("name")), "pass@1": str(item.get("pass1") or item.get("pass_at_1") or ""), "создан": when(item.get("created_at"))} for item in items], [("id", "id"), ("набор", "набор"), ("pass@1", "pass@1"), ("создан", "создан")]) if items else "(отчётов нет)"),
    Call(("learning", "distill"), "извлечь процедуру из журналов задач в навык (черновик фреймворка)", "admin:learning:distill", (o("task_ids", nargs="+"),), lambda ns: {"task_ids": ns.task_ids}, pretty),
    Call(("learning", "propose"), "предложить правку по нерешённым задачам оценки", "admin:learning:propose", (o("report_id"), o("--dataset", default=""), o("--base", default="")), pick("report_id", "dataset", "base"), pretty),
    Call(("learning", "list"), "предложения цикла улучшения", "admin:learning:list", (o("--limit", type=int, default=50),), pick("limit"), lambda items: table([{"id": str(item.get("id")), "название": str(item.get("title")), "статус": str(item.get("status")), "оценка": str(item.get("verdict") or "—"), "фреймворк": str(item.get("framework_id") or "—")} for item in items], [("id", "id"), ("название", "название"), ("статус", "статус"), ("оценка", "оценка"), ("фреймворк", "фреймворк")]) if items else "(предложений нет)"),
    Call(("learning", "show"), "предложение: текст навыка и отчёт оценки", "admin:learning:show", (o("proposal_id"),), pick("proposal_id"), lambda value: chr(10).join(str(part) for part in (value.get("skill") or "", value.get("report") or "", pretty(value.get("proposal"))) if part)),
    Call(("learning", "evaluate"), "оценить предложение на контрольной части набора", "admin:learning:evaluate", (o("proposal_id"), o("--dataset", default=""), o("--reruns", type=int)), pick("proposal_id", "dataset", "reruns"), _report),
    Call(("learning", "apply"), "применить прошедшее оценку предложение (только человек)", "admin:learning:apply", (o("proposal_id"), o("--scope", default=""), o("--scope-ref", default="")), lambda ns: {"proposal_id": ns.proposal_id, "scope": ns.scope, "scope_ref": ns.scope_ref}, pretty),
    Call(("learning", "reject"), "отклонить предложение", "admin:learning:reject", (o("proposal_id"),), pick("proposal_id"), pretty),
    Call(("eval", "show"), "отчёт текстом", "admin:eval:show", (o("report_id"),), pick("report_id"), _report),
    Call(("blueprint", "show"), "blueprint проекта", "admin:blueprint:show", (o("root", nargs="?", default=""),), lambda ns: {"root": ns.root or "."}, pretty),
    Call(("blueprint", "check"), "проверить готовность окружения (initialize → verify)", "admin:blueprint:check", (o("root", nargs="?", default=""),), lambda ns: {"root": ns.root or "."}, lambda value: "\n".join([f"{'готово' if value.get('ok') else 'не готово'}: {value.get('message')}"] + [f"  {step.get('stage')}: {'✓' if step.get('ok') else '✗'} {short(step.get('output'), 160)}" for step in value.get("steps") or []])),
    Call(("blueprint", "maintain"), "обновить окружение командой maintenance", "admin:blueprint:maintain", (o("root", nargs="?", default=""),), lambda ns: {"root": ns.root or "."}, lambda step: f"{'готово' if step.get('ok') else 'не удалось'} · {short(step.get('output'), 300)}"),
    Call(("decision", "list"), "точки решений и их решатели", "admin:decision:list", (), lambda ns: {}, pretty),
    Call(("decision", "bind"), "назначить решателя точки (к «модель» — только с отчётом оценки)", "admin:decision:bind", (o("point"), o("decider"), o("--scope", default="system"), o("--report", help="идентификатор отчёта оценки (основание сдвига границы)")), lambda ns: {"point": ns.point, "decider": ns.decider, "scope": ns.scope, "eval_report": ns.report}, lambda row: f"{row.get('point') or row.get('id')}: решатель {row.get('decider')}"),
    Call(("decision", "unbind"), "снять привязку точки", "admin:decision:unbind", (o("point"), o("--scope", default="session")), lambda ns: {"point": ns.point, "scope": ns.scope}, lambda value: "снято"),
    Call(("sandbox", "status"), "песочница: рантайм, доступность", "admin:sandbox:status", (), lambda ns: {}, pretty),
    Call(("sandbox", "run"), "выполнить команду в песочнице (диагностика): chebubryator3000 sandbox run -- pytest -q", "admin:sandbox:run", (o("--timeout", type=float, default=60.0), o("command", nargs=argparse.REMAINDER, help="после --")), lambda ns: {"command": " ".join(ns.command).lstrip("- ").strip(), "timeout_s": ns.timeout}, _stdout),
    Call(("sandbox", "history"), "исполненные в песочнице команды", "admin:sandbox:history", (o("--run", help="ход"), o("--limit", type=int, default=50)), lambda ns: {"run_id": ns.run, "limit": ns.limit}, lambda items: table([{"ход": str(item.get("run_id") or ""), "команда": short(item.get("command"), 70), "код": str(item.get("exit_code")), "когда": when(item.get("started_at") or item.get("time"))} for item in items], [("ход", "ход"), ("команда", "команда"), ("код", "код"), ("когда", "когда")]) if items else "(пусто)"),
    Call(("sandbox", "build"), "собрать образ песочницы", "admin:sandbox:build", (), lambda ns: {}, lambda value: f"{'собран' if value[0] else 'не собран'}: {value[1] if len(value) > 1 else ''}"),
    Call(("memory", "list"), "записи памяти", "admin:memory:list", (o("--limit", type=int, default=50), o("--namespace"), o("--all", action="store_true")), lambda ns: {"limit": ns.limit, "namespace": ns.namespace, "include_inactive": ns.all}, lambda items: table([{"id": str(item.get("id") or "?"), "тип": str(item.get("type") or "?"), "текст": short(item.get("content") or "", 80), "когда": when(item.get("created_at"))} for item in items], [("id", "id"), ("тип", "тип"), ("текст", "текст"), ("когда", "когда")]) if items else "(пусто)"),
    Call(("memory", "search"), "найти в памяти", "admin:memory:search", (o("query"), o("--limit", type=int, default=5)), lambda ns: {"query": ns.query, "limit": ns.limit}, lambda hits: "\n".join(f"  {float(hit.get('score') or 0):.2f}  {short((hit.get('record') or {}).get('content', ''), 120)}" for hit in hits) or "(не найдено)"),
    Call(("memory", "add"), "записать в память", "admin:memory:save", (o("content", nargs="+"), o("--type", default="feedback"), o("--namespace", default="personal")), lambda ns: {"content": " ".join(ns.content), "type": ns.type, "namespace": ns.namespace}, lambda row: f"запись {row.get('id') if isinstance(row, dict) else row}"),
    Call(("memory", "forget"), "забыть запись", "admin:memory:forget", (o("record_id"), o("--reason")), lambda ns: {"record_id": ns.record_id, "reason": ns.reason}, lambda row: f"забыта запись {row.get('id') if isinstance(row, dict) else row}"),
    Call(("memory", "stats"), "статистика памяти", "admin:memory:stats", (), lambda ns: {}, pretty),
    Call(("memory", "consolidate"), "укрупнить и почистить память", "admin:memory:consolidate", (o("--session"),), lambda ns: {"session_id": ns.session}, pretty),
    Call(("skills", "list"), "навыки (SKILL.md) владельца и проектов", "admin:skill:list", (), lambda ns: {}, pretty),
    Call(("procedure", "list"), "запуски процедур", "admin:procedure:list", (o("--status"), o("--session"), o("--limit", type=int, default=50)), lambda ns: {"status": ns.status, "session_id": ns.session}, lambda items: table([{"id": str(item.get("id") or "?"), "статус": str(item.get("status") or "?"), "задача": str(item.get("task_id") or ""), "когда": when(item.get("created_at"))} for item in items], [("id", "id"), ("статус", "статус"), ("задача", "задача"), ("когда", "когда")]) if items else "(пусто)"),
    Call(("procedure", "show"), "экземпляр процедуры", "admin:procedure:get", (o("run_id"),), pick("run_id"), pretty),
    Call(("procedure", "steps"), "шаги экземпляра", "admin:procedure:steps", (o("run_id"),), pick("run_id"), pretty),
    Call(("procedure", "cancel"), "отменить процедуру", "admin:procedure:cancel", (o("run_id"),), pick("run_id"), lambda row: f"{row.get('id')}: {row.get('status')}"),
    Call(("procedure", "resume"), "продолжить ожидавшую человека процедуру", "admin:procedure:resume", (o("run_id"),), lambda ns: {"run_id": ns.run_id, "interface": "cli"}, lambda result: str((result.get("text") if isinstance(result, dict) else result) or "продолжено")),
    Call(("procedure", "run"), "запустить процедуру типа задачи (ход идёт в фоне)", "admin:procedure:run_task", (o("task_id"), o("--session", required=True), o("--cwd"), o("--inputs", help="JSON входов")), lambda ns: {"task_id": ns.task_id, "session_id": ns.session, "root": ns.cwd, "inputs": json.loads(ns.inputs) if ns.inputs else None}, lambda result: "ход запущен: " + str((result.get("run") or {}).get("id") if isinstance(result, dict) and isinstance(result.get("run"), dict) else result)),
    Call(("openspec", "validate"), "проверить изменение OpenSpec", "admin:openspec:validate", (o("name"), o("--cwd", default=""), o("--lenient", action="store_true")), lambda ns: {"root": ns.cwd or ".", "name": ns.name, "strict": not ns.lenient}, pretty),
    Call(("openspec", "index"), "проиндексировать изменение (задачи ↔ требования)", "admin:openspec:index", (o("name"), o("--cwd", default="")), lambda ns: {"root": ns.cwd or ".", "name": ns.name}, pretty),
    Call(("openspec", "trace"), "след: требование → задача → ход → гейт", "admin:openspec:trace", (o("name"), o("--cwd", default="")), lambda ns: {"root": ns.cwd or ".", "name": ns.name}, pretty),
    Call(("openspec", "sync"), "создать задачи репозитория по изменению", "admin:openspec:sync_tasks", (o("name"), o("--session", required=True), o("--cwd", default=""), o("--project"), o("--parent"), o("--kind", default="openspec.task")), lambda ns: {"root": ns.cwd or ".", "name": ns.name, "session_id": ns.session, "project_id": ns.project, "parent_id": ns.parent, "kind": ns.kind}, pretty),
    Call(("openspec", "resync"), "пересинхронизировать задачи после изменения требований: diff «требование ↔ задача»", "admin:openspec:resync", (o("name"), o("--session", required=True), o("--cwd", default=""), o("--project")), lambda ns: {"root": ns.cwd or ".", "name": ns.name, "session_id": ns.session, "project_id": ns.project}, pretty),
    Call(("openspec", "complete"), "все ли задачи изменения завершены", "admin:openspec:complete", (o("name"), o("--cwd", default="")), lambda ns: {"root": ns.cwd or ".", "name": ns.name}, pretty),
    Call(("openspec", "tick"), "отметить пункт задачи (с проверкой)", "admin:openspec:tick", (o("name"), o("item_id"), o("--cwd", default=""), o("--verified-by", default="human")), lambda ns: {"root": ns.cwd or ".", "name": ns.name, "item_id": ns.item_id, "verified_by": ns.verified_by}, pretty),
    Call(("openspec", "archive"), "заархивировать изменение", "admin:openspec:archive", (o("name"), o("--cwd", default=""), o("--reason")), lambda ns: {"root": ns.cwd or ".", "name": ns.name, "reason": ns.reason or ""}, pretty),
    Call(("channels", "list"), "канал уведомлений Telegram: состояние", "admin:channels:list", (), lambda ns: {}, pretty),
    Call(("channels", "chats"), "чаты, откуда боту уже писали", "admin:channels:chats", (), lambda ns: {}, lambda items: "\n".join(f"  {item.get('type')}: {item.get('chat_id')} {item.get('title') or ''}".rstrip() for item in items) or "боту ещё никто не писал — напишите ему любое сообщение"),
    Call(("channels", "set"), "задать получателя Telegram и включить канал", "admin:channels:set", (o("chat_id"), o("--no-mirror", type=int, default=0)), lambda ns: {"chat_id": ns.chat_id, "mirror": not ns.no_mirror}, _state),
    Call(("channels", "test"), "отправить проверочное сообщение в Telegram", "admin:channels:test", (), lambda ns: {}, _state),
    Call(("outbox", "list"), "очередь внешних записей", "admin:outbox:list", (o("--status"), o("--limit", type=int, default=50)), lambda ns: {"status": ns.status, "limit": ns.limit}, _outbox),
    Call(("outbox", "deliver"), "отправить предложение (пройдя гейт)", "admin:outbox:deliver", (o("item_id"),), pick("item_id"), _state),
    Call(("outbox", "retry"), "повторить отправку", "admin:outbox:retry", (o("item_id"),), pick("item_id"), _state),
    Call(("outbox", "cancel"), "отменить отправку", "admin:outbox:cancel", (o("item_id"),), pick("item_id"), _state),
    Call(("outbox", "flush"), "отправить всё готовое", "admin:outbox:flush", (), lambda ns: {}, lambda value: f"отправлено: {value.get('delivered')}"),
    Call(("budget", "status"), "бюджеты по областям и их расход", "admin:budget:status", (), lambda ns: {}, lambda items: "\n".join(f"  {item.get('scope')}: {item.get('describe')}" for item in items) or "бюджеты не заданы"),
    Call(("budget", "set"), "задать лимиты области (JSON: money, tokens, steps, seconds, period)", "admin:budget:set", (o("scope"), o("limits", help="JSON лимитов"), o("--ref", default="")), lambda ns: {"scope": ns.scope, "ref": ns.ref, "limits": json.loads(ns.limits)}, lambda value: f"лимиты заданы: {value.get('scope')}"),
    Call(("config", "show"), "конфигурация (без домашних путей)", "admin:config:get", (), lambda ns: {}, pretty),
    Call(("config", "set"), "записать ключ (точечный путь); применяется после перезапуска ядра", "admin:config:set", (o("key"), o("value")), lambda ns: {"key": ns.key, "value": ns.value}, lambda value: f"{value.get('key')} = {value.get('value')} · перезапустите ядро: chebubryator3000 daemon restart"),
    Call(("audit", "list"), "журнал аудита (неизменяемый)", "api:audit", (o("--action"), o("--limit", type=int, default=100)), lambda ns: {"action": ns.action, "limit": ns.limit}, lambda items: table([{"когда": when(item.get("ts") or item.get("time") or item.get("created_at")), "действие": item.get("action"), "субъект": short(json.dumps(item.get("actor"), ensure_ascii=False) if not isinstance(item.get("actor"), str) else item["actor"], 40), "объект": short(item.get("object"), 50)} for item in items], [("когда", "когда"), ("действие", "действие"), ("субъект", "субъект"), ("объект", "объект")]) if items else "(пусто)"),
    Call(("traces", "list"), "последние спаны или трасса целиком (--trace): время и стоимость", "api:traces", (o("--trace"), o("--limit", type=int, default=50)), lambda ns: {"trace_id": ns.trace, "limit": ns.limit}, _spans),
    Call(("traces", "show"), "трасса для чтения: дерево спанов, время, стоимость, задача, ввод и вывод модели и инструментов", "api:trace_view", (o("trace_id"),), pick("trace_id"), _trace_view),
    Call(("logs", "tail"), "хвост журнала ядра", "admin:log:tail", (o("--lines", type=int, default=100),), lambda ns: {"lines": ns.lines}, _logs),
]


def _file(value: str) -> Any:
    """JSON или путь к YAML/JSON-файлу."""
    text = value.strip()
    if text.startswith("{"):
        return json.loads(text)
    path = Path(text)
    if not path.is_file():
        raise ValueError(f"«{value}» — не JSON и не существующий файл")
    return yaml.safe_load(path.read_text("utf-8"))


__all__ = ["CALLS", "Call"]
