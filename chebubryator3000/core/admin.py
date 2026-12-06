"""Административные операции ядра — через тот же контракт «ядро ↔ интерфейс», что и диалог (FR-UI-004).

Правила, секреты, MCP, плагины, хуки, расписание, календари, триггеры, оценка, blueprint, решения, песочница, память,
процедуры, OpenSpec, аутбокс, профили и бюджеты настраиваются в процессе демона: CLI и веб не открывают журнал ядра
из второго процесса. Таблица операций явная — ``(домен, операция) → функция (core, args, actor)``; неизвестная
операция — ошибка. Секреты коннекторов записываются, но наружу отдаются только имена (I-17).

Домены ``gateway``, ``core``, ``desktop``, ``doctor`` и ``automaton`` — управление самой установкой из интерфейса
(FR-UI-018, FR-UI-019, FR-UI-020, FR-UI-021, FR-UI-023, FR-UI-024): модель и ключ, перезапуск ядра, окно приложения и
ярлык, диагностика, эталонный автомат. Формы для всех операций интерфейс строит по манифесту — ``core/admin_manifest.py``.
"""

from __future__ import annotations

import os
import platform
import sys
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from chebubryator3000 import __version__
from chebubryator3000.core import doctor
from chebubryator3000.core.compat import convert
from chebubryator3000.core.config import BudgetLimits, CoreConfig
from chebubryator3000.core.diagnostics import automaton_report
from chebubryator3000.core.errors import NotFound, ValidationError
from chebubryator3000.core.events import Actor
from chebubryator3000.core.evals.builtin_sets import PREFIX, builtin_datasets, dataset_named
from chebubryator3000.core.frameworks.mast import checklist
from chebubryator3000.core.frameworks.presets import apply_preset
from chebubryator3000.core.gateway import manager as gateway_manager
from chebubryator3000.core.jsonutil import json_loads
from chebubryator3000.core.mcp.service import owner_entry, spec_from

Op = Callable[[Any, dict[str, Any], Actor], Any]
Operations = dict[str, dict[str, Op]]


def _ctx(core: Any, args: dict[str, Any], actor: Actor, cwd: Path) -> Any:
    from chebubryator3000.core.tools.base import ToolContext

    session_id = str(args.get("session_id") or "")
    return ToolContext(run_id="", session_id=session_id, task_id=None, cwd=cwd, actor=actor, services=core, interface=str(args.get("interface") or "cli"), project_id=core.project_id_of(session_id) if session_id else None)


def _root(args: dict[str, Any]) -> Path:
    path = Path(str(args.get("root") or args.get("cwd") or ".")).resolve()
    if not path.is_dir():
        raise NotFound(f"Папка {path} не существует", code="project.missing")
    return path


def _trusted(core: Any, root: Path) -> bool:
    project = core.projects.resolve(root)
    return bool(project and project.trusted)


def _dt(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError as exc:
        raise ValidationError(f"«{value}» — не время ISO (например, 2026-12-31T09:00)", code="args.time") from exc


def _need(service: Any, name: str) -> Any:
    if service is None:
        raise NotFound(f"Служба «{name}» в этом ядре выключена", code=f"{name}.disabled")
    return service


# --- правила, секреты, конфигурация ----------------------------------------------------------------------------------------


def _rules_list(core: Any, args: dict[str, Any], actor: Actor) -> Any:
    """Правила для таблицы интерфейса: действующие или вместе с деактивированными (``active=False`` значит «не только
    действующие»). У каждой строки — пометка ``active``: хранилище выдаёт правила без неё."""
    store = core.rule_store
    rows = [(rule, True) for rule in store.all(active=True)]
    if not args.get("active", True):
        rows += [(rule, False) for rule in store.all(active=False)]
    return [{**rule.to_dict(), "active": live} for rule, live in rows]


def _rules_add(core: Any, args: dict[str, Any], actor: Actor) -> Any:
    rule = args.get("rule")
    if isinstance(rule, str):
        rule = json_loads(rule) or {}
    return core.rule_store.add(dict(rule or {}), scope=str(args.get("scope") or "session"), actor=actor, session_id=args.get("session_id"), project_id=args.get("project_id"))


def _stored_config(core: Any) -> dict[str, Any]:
    """Конфигурация для правки: основа — файл, как он есть, поверх — текущие значения процесса. Так правки накапливаются,
    а переменные окружения не превращаются в записи файла."""
    stored: dict[str, Any] = {}
    if core.home.config_file.is_file():
        stored = yaml.safe_load(core.home.config_file.read_text("utf-8")) or {}
    return {**core.config.to_dict(), **stored}


def _write_config(core: Any, mutate: Any) -> None:
    """Изменить ``config.yaml`` (FR-UI-026): читается файл, изменение применяется к словарю и записывается целиком."""
    data = _stored_config(core)
    mutate(data)
    CoreConfig.from_dict(data, home=core.home).save()


def _config_set(core: Any, args: dict[str, Any], actor: Actor) -> Any:
    """Записать ключ в ``config.yaml`` (точечный путь); тип берётся у прежнего значения; применяется после перезапуска.
    Правки накапливаются: основа — файл, как он есть, а не конфигурация процесса с её переменными окружения."""
    data = _stored_config(core)
    node: Any = data
    parts = str(args["key"]).split(".")
    for part in parts[:-1]:
        node = node.setdefault(part, {})
        if not isinstance(node, dict):
            raise NotFound(f"«{'.'.join(parts[:-1])}» — не раздел конфигурации", code="config.key")
    if parts[-1] not in node:
        raise NotFound(f"В конфигурации нет ключа «{args['key']}»", code="config.key")
    current = node[parts[-1]]
    value = args.get("value")
    try:
        if isinstance(current, bool):
            value = str(value).lower() in ("1", "true", "yes", "on")
        elif isinstance(current, int):
            value = int(value)
        elif isinstance(current, float):
            value = float(value)
        elif isinstance(current, list):
            value = [item.strip() for item in value.split(",")] if isinstance(value, str) else list(value or [])
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"«{value}» не подходит для ключа «{args['key']}» (ожидался {type(current).__name__})", code="config.value") from exc
    node[parts[-1]] = value
    CoreConfig.from_dict(data, home=core.home).save()
    return {"key": args["key"], "value": value, "restart": True}


# --- расширения из интерфейса: фреймворки и MCP-серверы (FR-FW-008, FR-UI-026, FR-UI-027) --------------------------------


def _framework_create(core: Any, args: dict[str, Any], actor: Actor) -> Any:
    """Создать фреймворк из манифеста, собранного в интерфейсе (FR-FW-008, FR-UI-027): пресеты агентности и контроля
    накладываются на явные поля. Манифест с нарушениями не регистрируется — возвращается перечень нарушений, чтобы
    владелец поправил форму, а не поднимал версию; прошедший проверку становится черновиком, активация — отдельное
    решение человека."""
    from chebubryator3000.core.frameworks.validate import validate

    manifest = args.get("manifest")
    if not isinstance(manifest, dict):
        raise ValidationError("Манифест — объект JSON", code="framework.manifest")
    agency, control = str(args.get("agency") or ""), str(args.get("control") or "")
    try:
        prepared = apply_preset(dict(manifest), agency=agency or None, control=control or None) if agency or control else dict(manifest)
    except ValueError as exc:  # неизвестный пресет — ошибка формы, а не сбой ядра
        raise ValidationError(str(exc), code="framework.preset") from exc
    violations = [str(item) for item in validate(prepared)]
    if violations:
        return {"framework": None, "violations": violations, "validated": False, "manifest": prepared}
    framework = core.frameworks.register(prepared, by=actor)
    violations = [str(item) for item in core.frameworks.validate(framework.id)]  # проверка переводит черновик в «проверен»
    return {"framework": core.frameworks.require(framework.id).to_dict(), "violations": violations, "validated": not violations, "manifest": core.frameworks.manifest(framework.id)}


async def _framework_synthesize(core: Any, args: dict[str, Any], actor: Actor) -> Any:
    """Черновик манифеста по описанию процесса: предлагает модель, проверяет код (FR-FW-008, FR-UI-027). Без активации."""
    framework, violations = await core.frameworks.synthesize(str(args["description"]), gateway=core.gateway, by=actor)
    return {"framework": framework.to_dict() if framework is not None else None, "violations": [str(item) for item in violations]}


def _tool_brief(tool: Any) -> dict[str, Any]:
    """Инструмент одной строкой: имя, описание, эффект и уровень риска словом — для списка в интерфейсе (сам объект
    инструмента не сериализуется)."""
    level = getattr(tool, "risk_level", None)
    return {"name": tool.name, "description": str(tool.description)[:400], "effect": getattr(getattr(tool, "effect", ""), "value", ""), "risk_level": getattr(level, "name", str(level)).lower(), "namespace": getattr(tool, "namespace", "")}


async def _mcp_tools(core: Any, args: dict[str, Any], actor: Actor) -> Any:
    """Инструменты серверов сессии — словарями: подключение асинхронное, поэтому и операция асинхронная."""
    tools = await _need(core.mcp, "mcp").prepare(str(args.get("session_id") or ""), root=_root(args), trusted=_trusted(core, _root(args)), only=list(args["only"]) if args.get("only") else None)
    return [_tool_brief(tool) for tool in tools]


def _mcp_root(core: Any, args: dict[str, Any]) -> tuple[Path | None, bool]:
    """Папка проекта, если она указана, и её доверие: серверы проекта читаются только в доверенной папке."""
    if not args.get("cwd"):
        return None, False
    root = _root(args)
    return root, _trusted(core, root)


def _mcp_servers(core: Any, args: dict[str, Any], actor: Actor) -> Any:
    service = _need(core.mcp, "mcp")
    root, trusted = _mcp_root(core, args)
    return service.states(str(args.get("session_id") or ""), root=root, trusted=trusted)


async def _mcp_add(core: Any, args: dict[str, Any], actor: Actor) -> Any:
    """Добавить сервер уровня владельца из интерфейса (FR-UI-026): описание проверяется, записывается в ``config.yaml``,
    сервер подключается сразу — без перезапуска ядра."""
    service = _need(core.mcp, "mcp")
    data = args.get("server")
    if not isinstance(data, dict):
        raise ValidationError("Сервер — объект JSON", code="mcp.server")
    entry = owner_entry(data)
    if any(item.name == entry["name"] for item in service.owner_specs()):
        raise ValidationError(f"Сервер «{entry['name']}» уже задан: удалите его или выберите другое имя", code="mcp.server.exists")

    def mutate(config: dict[str, Any]) -> None:
        config.setdefault("mcp", []).append(entry)

    _write_config(core, mutate)
    core.config.mcp = [*(core.config.mcp or []), entry]
    await service.connect(spec_from(entry, "config"))
    return {"added": True, **service.state(spec_from(entry, "config"))}


async def _mcp_remove(core: Any, args: dict[str, Any], actor: Actor) -> Any:
    """Удалить сервер уровня владельца (FR-UI-026); серверы проекта и фреймворков не трогает."""
    service = _need(core.mcp, "mcp")
    name = str(args["name"])
    if all(item.name != name for item in service.owner_specs()):
        raise NotFound(f"Сервер «{name}» не найден среди серверов владельца", code="mcp.server-not-found")

    def keep(item: Any) -> bool:
        return not (isinstance(item, dict) and str(item.get("name") or "") == name)

    def mutate(config: dict[str, Any]) -> None:
        config["mcp"] = [item for item in config.get("mcp") or [] if keep(item)]

    _write_config(core, mutate)
    core.config.mcp = [item for item in core.config.mcp or [] if keep(item)]
    await service.drop(name)
    return {"removed": name}


async def _mcp_test(core: Any, args: dict[str, Any], actor: Actor) -> Any:
    """Проверить подключение к серверу, не сохраняя (FR-UI-026): кандидат из формы или уже сохранённый сервер."""
    service = _need(core.mcp, "mcp")
    data = args.get("server")
    if isinstance(data, dict) and data:
        return await service.probe(spec_from(data, "candidate"))
    name = str(args.get("name") or "")
    spec = next((item for item in service.owner_specs() if item.name == name), None)
    if spec is None:
        raise NotFound(f"Укажите описание сервера или имя сохранённого сервера («{name}» не найден)", code="mcp.server-not-found")
    return await service.probe(spec)


async def _mcp_login(core: Any, args: dict[str, Any], actor: Actor) -> Any:
    """Вход к серверу через браузер владельца (FR-UI-026, FR-EXT-002); согласие даёт человек на странице сервера."""
    return await _need(core.mcp, "mcp").login(str(args["name"]), open_browser=bool(args.get("browser", True)))


async def _mcp_logout(core: Any, args: dict[str, Any], actor: Actor) -> Any:
    service = _need(core.mcp, "mcp")
    name = str(args["name"])
    if all(item.name != name for item in service.owner_specs()):
        raise NotFound(f"Сервер «{name}» не найден среди серверов владельца", code="mcp.server-not-found")
    removed = service.logout(name)
    await service.forget(name)
    return {"name": name, "forgotten": removed}


def _logs_tail(core: Any, args: dict[str, Any], actor: Actor) -> Any:
    lines = core.home.log_file.read_text(encoding="utf-8", errors="replace").splitlines() if core.home.log_file.is_file() else []
    return lines[-int(args.get("lines") or 100) :]


# --- установка: шлюз, ядро, приложение, диагностика, автомат (FR-UI-019, FR-UI-020, FR-UI-023, FR-UI-024) -------------------


def _core_info(core: Any) -> dict[str, Any]:
    """Работающее ядро одним снимком: версия, процесс, платформа, пути, счётчики — для экрана «О ядре» (FR-UI-020)."""
    home = core.home
    started = float((core.endpoint or {}).get("started_at") or 0)
    return {
        "version": __version__,
        "pid": os.getpid(),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "home": str(home.root),
        "paths": {
            "config": str(home.config_file),
            "catalog": str(home.catalog_file),
            "database": str(home.db_file),
            "log": str(home.log_file),
            "daemon_log": str(home.logs_dir / "daemon.log"),
            "gateway_env": str(home.gateway_env_file),
            "exports": str(home.exports_dir),
        },
        "url": str((core.endpoint or {}).get("url") or ""),
        "started_at": started,
        "uptime_s": round(time.time() - started, 1) if started else None,
        "gateway_mode": core.config.gateway.mode,
        "gateway_note": core.gateway_note,
        "tools": len(core.registry.names()),
        "skills": len(core.skills.names()),
        "restartable": core.restart_hook is not None,
        "stoppable": core.shutdown_hook is not None,
    }


def _core_restart(core: Any, args: dict[str, Any], actor: Actor) -> Any:
    """Перезапуск по кнопке (FR-UI-020): новое ядро занимает тот же адрес с тем же токеном, страница переподключается."""
    accepted = core.request_restart()
    core.audit.record("core.restart", actor=actor, object="core", detail={"accepted": accepted})
    return {"restarting": accepted, "reason": "" if accepted else "ядро запущено без службы процесса — перезапустите его вручную"}


def _core_stop(core: Any, args: dict[str, Any], actor: Actor) -> Any:
    if core.shutdown_hook is None:
        raise NotFound("Это ядро не останавливается по команде", code="core.stop-unsupported")
    core.audit.record("core.stop", actor=actor, object="core")
    core.shutdown_hook()
    return {"stopping": True}


def _daemon_log(core: Any, args: dict[str, Any], actor: Actor) -> Any:
    from chebubryator3000.core.service import log_tail

    return log_tail(core.home, int(args.get("lines") or 40))


async def _doctor(core: Any, args: dict[str, Any], actor: Actor) -> Any:
    """Тот же набор проверок, что и ``chebubryator3000 doctor`` (NFR-008) — плюс состояние песочницы работающего ядра."""
    report = await doctor.examine(core.home, network=bool(args.get("network", True)), sandbox=await core.sandbox.policy_state())
    core.audit.record("doctor.run", actor=actor, object="install", detail={"ok": report["ok"], "errors": report["errors"]})
    return report


async def _automaton(core: Any, args: dict[str, Any], actor: Actor) -> Any:
    from chebubryator3000.core.api import CoreApi

    report = await automaton_report(CoreApi(core), cwd=str(args.get("cwd") or ""), interface="web")
    core.audit.record("automaton.run", actor=actor, object=report["session_id"], detail={"ok": report["ok"], "passed": report["passed"], "total": report["total"]})
    return report


def _desktop(core: Any, args: dict[str, Any], actor: Actor, action: str) -> Any:
    from chebubryator3000 import desktop

    if action == "describe":
        return desktop.describe(core.home)
    if action == "open":
        if core.page_url_hook is None:
            raise NotFound("Ядро запущено без службы процесса — адрес страницы неизвестен", code="desktop.no-service")
        target = desktop.show(desktop.find_browser(), core.page_url_hook(), core.home)
        core.audit.record("desktop.open", actor=actor, object="window", detail={"window": target.get("window")})
        return target
    if action == "shortcut":
        made = desktop.create_shortcut(core.home, desktop=bool(args.get("desktop")), icon=desktop.icon_file())
        core.audit.record("desktop.shortcut", actor=actor, object="start-menu", detail={"count": len(made["created"])})
        return made
    removed = desktop.remove_shortcut(core.home, desktop=bool(args.get("desktop")))
    core.audit.record("desktop.shortcut_removed", actor=actor, object="start-menu", detail={"count": len(removed["removed"])})
    return removed


# --- сборка таблицы -------------------------------------------------------------------------------------------------------


def operations() -> Operations:
    return {
        "rule": {
            "list": _rules_list,
            "add": _rules_add,
            "remove": lambda core, args, actor: core.rule_store.deactivate(str(args["rule_id"]), actor=actor),
            "check": lambda core, args, actor: core.explain.tool(str(args.get("session_id") or ""), str(args["tool"]), dict(args.get("args") or {})),
        },
        "secret": {
            "set": lambda core, args, actor: core.secrets.set(str(args["name"]), str(args["value"])) or {"name": args["name"], "saved": True},
            "remove": lambda core, args, actor: {"removed": core.secrets.delete(str(args["name"]))},
            "status": lambda core, args, actor: _need(core.secrets, "secrets").status(),
        },
        "config": {
            "get": lambda core, args, actor: core.config.to_dict(),
            "set": _config_set,
        },
        "log": {"tail": _logs_tail},
        "mcp": {
            "describe": lambda core, args, actor: _need(core.mcp, "mcp").describe(),
            "tools": _mcp_tools,
            "servers": _mcp_servers,
            "add": _mcp_add,
            "remove": _mcp_remove,
            "test": _mcp_test,
            "login": _mcp_login,
            "logout": _mcp_logout,
        },
        "plugin": {
            "list": lambda core, args, actor: _need(core.plugins, "plugins").list(),
            "inspect": lambda core, args, actor: _need(core.plugins, "plugins").inspect(str(args["source"])),
            "install": lambda core, args, actor: _need(core.plugins, "plugins").install(str(args["source"]), by=actor, confirmed=bool(args.get("confirmed"))),
            "uninstall": lambda core, args, actor: _need(core.plugins, "plugins").uninstall(str(args["name"]), by=actor) or {"uninstalled": args["name"]},
            "enable": lambda core, args, actor: _need(core.plugins, "plugins").set_enabled(str(args["name"]), bool(args.get("enabled", True)), by=actor),
            "convert": lambda core, args, actor: convert(str(args["source"]), str(args["target"]), name=str(args["name"])),
        },
        "hook": {
            "list": lambda core, args, actor: _need(core.hooks, "hooks").definitions(str(args.get("session_id") or ""), root=_root(args), trusted=_trusted(core, _root(args))),
            "approve_project": lambda core, args, actor: {"hash": _need(core.hooks, "hooks").approve_project(_root(args), core.identity.owner())},
        },
        "schedule": {
            "add": lambda core, args, actor: _need(core.scheduler, "scheduler").add(kind=str(args["kind"]), action=dict(args.get("action") or {}), title=str(args.get("title") or ""), cron=str(args.get("cron") or ""), at=args.get("at"), tz=str(args.get("tz") or ""), misfire=str(args.get("misfire") or ""), by=actor),
            "remove": lambda core, args, actor: _need(core.scheduler, "scheduler").remove(str(args["job_id"]), by=actor),
        },
        "calendar": {
            "status": lambda core, args, actor: _need(core.calendar, "calendar").status(),
            "events": lambda core, args, actor: _need(core.calendar, "calendar").events(_dt(args["start"]), _dt(args["end"]), calendars=list(args["calendars"]) if args.get("calendars") else None),
            "write": _calendar_write,
            "refresh": lambda core, args, actor: _need(core.calendar, "calendar").refresh(str(args["name"])),
        },
        "trigger": {
            "rules": lambda core, args, actor: {name: rule.describe() for name, rule in _need(core.triggers, "triggers").rules().items()},
            "list": lambda core, args, actor: _need(core.triggers, "triggers").list(source=args.get("source"), limit=int(args.get("limit") or 50)),
            "status": lambda core, args, actor: _need(core.triggers, "triggers").status(),
            "poll": lambda core, args, actor: _need(core.triggers, "triggers").poll(str(args["source"])),
        },
        "eval": {
            "run": _eval_run,
            "list": lambda core, args, actor: _need(core.evals, "evals").list(limit=int(args.get("limit") or 50)),
            "show": lambda core, args, actor: _eval_report(core, str(args["report_id"])),
            "compare": lambda core, args, actor: _eval_report(core, _need(core.evals, "evals").compare(str(args["first"]), str(args["second"]), by=actor).id),
            "from_traces": lambda core, args, actor: {"yaml": _need(core.evals, "evals").from_traces(list(args["task_ids"]), name=str(args.get("name") or "from-traces"))},
            "builtin": lambda core, args, actor: _eval_builtin(),
        },
        "learning": {
            "list": lambda core, args, actor: _need(core.learning, "learning").list(),
            "show": lambda core, args, actor: _need(core.learning, "learning").describe(str(args["proposal_id"])),
            "distill": lambda core, args, actor: _need(core.learning, "learning").distill([str(item) for item in args["task_ids"]], by=actor),
            "propose": lambda core, args, actor: _need(core.learning, "learning").propose(str(args["report_id"]), dataset=str(args.get("dataset") or ""), base=str(args.get("base") or ""), by=actor),
            "evaluate": lambda core, args, actor: _need(core.learning, "learning").evaluate(str(args["proposal_id"]), dataset=str(args.get("dataset") or ""), reruns=int(args.get("reruns") or 3), by=actor),
            "apply": lambda core, args, actor: _need(core.learning, "learning").apply(str(args["proposal_id"]), scope=str(args.get("scope") or ""), scope_ref=str(args.get("scope_ref") or ""), by=actor),
            "reject": lambda core, args, actor: _need(core.learning, "learning").reject(str(args["proposal_id"]), by=actor),
        },
        "blueprint": {
            "show": lambda core, args, actor: (plan.to_dict() if (plan := _need(core.readiness, "readiness").blueprint(_root(args))) is not None else None),
            "check": _ready,
            "maintain": lambda core, args, actor: _need(core.readiness, "readiness").maintain(_root(args), _ctx(core, args, actor, _root(args))),
            "knowledge": lambda core, args, actor: [list(pair) for pair in _need(core.readiness, "readiness").knowledge(_root(args), _need(core.readiness, "readiness").blueprint(_root(args)))],
        },
        "decision": {
            "list": lambda core, args, actor: core.decisions.to_dict(),
            "bind": lambda core, args, actor: core.bind_decision(str(args["point"]), str(args["decider"]), scope=str(args.get("scope") or "system"), by=actor, eval_report=args.get("eval_report")),
            "unbind": lambda core, args, actor: core.decisions.unbind(str(args["point"]), scope=str(args.get("scope") or "session"), by=actor) or {"point": args["point"]},
        },
        "sandbox": {
            "status": lambda core, args, actor: core.sandbox.status(),
            "history": lambda core, args, actor: core.sandbox.history(task_id=args.get("task_id"), run_id=args.get("run_id"), limit=int(args.get("limit") or 100)),
            "run": lambda core, args, actor: core.sandbox.run_command(str(args["command"]), _ctx(core, args, actor, _root(args)), timeout_s=float(args["timeout_s"]) if args.get("timeout_s") else 60.0),
            "build": lambda core, args, actor: core.sandbox.build_image(),
        },
        "memory": {
            "list": lambda core, args, actor: _need(core.memory, "memory").list(namespace=args.get("namespace"), type=args.get("type"), limit=int(args.get("limit") or 50), include_inactive=bool(args.get("include_inactive"))),
            "search": lambda core, args, actor: _need(core.memory, "memory").search(str(args["query"]), limit=int(args.get("limit") or 5)),
            "save": lambda core, args, actor: _need(core.memory, "memory").save(str(args["content"]), actor=actor, type=str(args.get("type") or "feedback"), namespace=str(args.get("namespace") or "personal")),
            "forget": lambda core, args, actor: _need(core.memory, "memory").forget(str(args["record_id"]), actor=actor, reason=str(args.get("reason") or "")),
            "stats": lambda core, args, actor: (_need(core.memory, "memory").stats() if core.memory is not None else {"enabled": False}),
            "consolidate": lambda core, args, actor: _need(core.memory, "memory").consolidate(actor=actor, session_id=str(args.get("session_id") or "")),
        },
        "skill": {"list": lambda core, args, actor: core.skills.to_dict()},
        "procedure": {
            "list": lambda core, args, actor: _need(core.procedures, "procedures").list(status=args.get("status"), task_id=args.get("task_id"), session_id=args.get("session_id")),
            "steps": lambda core, args, actor: _need(core.procedures, "procedures").steps(str(args["run_id"])),
            "get": lambda core, args, actor: _need(core.procedures, "procedures").require(str(args["run_id"])),
            "cancel": lambda core, args, actor: _need(core.procedures, "procedures").cancel(str(args["run_id"]), actor),
            "resume": lambda core, args, actor: _need(core.procedures, "procedures").resume(str(args["run_id"]), actor=actor, interface=str(args.get("interface") or "cli")),
            "run_task": lambda core, args, actor: _need(core.procedures, "procedures").run_task(task_id=str(args["task_id"]), session_id=str(args["session_id"]), actor=actor, interface=str(args.get("interface") or "cli"), inputs=dict(args.get("inputs") or {}), workspace_root=Path(args["root"]) if args.get("root") else None, wait=False),
        },
        "openspec": {
            "validate": lambda core, args, actor: _need(core.openspec, "openspec").validate(_root(args), str(args["name"]), strict=bool(args.get("strict", True))),
            "index": lambda core, args, actor: _need(core.openspec, "openspec").index(_root(args), str(args["name"]), project_id=args.get("project_id"), actor=actor),
            "trace": lambda core, args, actor: _need(core.openspec, "openspec").trace(_root(args), str(args["name"])),
            "sync_tasks": lambda core, args, actor: _need(core.openspec, "openspec").sync_tasks(_root(args), str(args["name"]), session_id=str(args["session_id"]), actor=actor, project_id=args.get("project_id"), parent_id=args.get("parent_id"), kind=str(args.get("kind") or "openspec.task")),
            "resync": lambda core, args, actor: _need(core.openspec, "openspec").resync(_root(args), str(args["name"]), session_id=str(args["session_id"]), actor=actor, project_id=args.get("project_id")),
            "complete": lambda core, args, actor: _need(core.openspec, "openspec").tasks_complete(_root(args), str(args["name"])),
            "tick": lambda core, args, actor: _need(core.openspec, "openspec").tick(_root(args), str(args["name"]), str(args["item_id"]), actor=actor, verified_by=str(args.get("verified_by") or "human")),
            "archive": lambda core, args, actor: _need(core.openspec, "openspec").archive(_root(args), str(args["name"]), actor=actor, reason=str(args.get("reason") or "")),
        },
        "outbox": {
            "list": lambda core, args, actor: _need(core.outbox, "outbox").list(status=args.get("status"), connector=args.get("connector"), session_id=args.get("session_id"), task_id=args.get("task_id"), limit=int(args.get("limit") or 100)),
            "deliver": lambda core, args, actor: _need(core.outbox, "outbox").deliver(str(args["item_id"])),
            "retry": lambda core, args, actor: _need(core.outbox, "outbox").retry(str(args["item_id"]), actor),
            "cancel": lambda core, args, actor: _need(core.outbox, "outbox").cancel(str(args["item_id"]), actor),
            "flush": lambda core, args, actor: {"delivered": _need(core.outbox, "outbox").flush()},
        },
        "profile": {
            "list": lambda core, args, actor: _need(core.profiles, "profiles").list(),
            "get": lambda core, args, actor: _need(core.profiles, "profiles").get(str(args["name"])),
            "load": lambda core, args, actor: _need(core.profiles, "profiles").load(str(args["source"]), by=actor),
            "remove": lambda core, args, actor: _need(core.profiles, "profiles").remove(str(args["name"]), by=actor) or {"removed": args["name"]},
        },
        "framework": {
            "register": lambda core, args, actor: core.frameworks.register(str(args["source"]), by=actor),
            "create": _framework_create,
            "synthesize": _framework_synthesize,
            "validate": lambda core, args, actor: [str(item) for item in core.frameworks.validate(str(args["framework_id"]), version=args.get("version"))],
            "versions": lambda core, args, actor: core.frameworks.versions(str(args["framework_id"])),
            "trust": lambda core, args, actor: core.frameworks.trust_summary(str(args["framework_id"]), version=args.get("version")),
            "manifest": lambda core, args, actor: core.frameworks.manifest(str(args["framework_id"]), version=args.get("version")),
            "explain": lambda core, args, actor: core.frameworks.explain(str(args["session_id"])),
            "mast": lambda core, args, actor: checklist(core.frameworks.manifest(str(args["framework_id"]), version=args.get("version")) or {}, framework_id=str(args["framework_id"]), profiles={profile.name: profile for profile in core.profiles.list()}),  # чек-лист отказов MAST (FR-TEAM-010)
            "installations": lambda core, args, actor: core.frameworks.installations(scope=args.get("scope"), scope_ref=args.get("scope_ref"), framework_id=args.get("framework_id")),
            "deactivate": lambda core, args, actor: core.frameworks.deactivate(str(args["framework_id"]), by=actor),
            "archive": lambda core, args, actor: core.frameworks.archive(str(args["framework_id"]), by=actor),
            "rollback": lambda core, args, actor: core.frameworks.rollback(str(args["framework_id"]), str(args["version"]), by=actor),
        },
        "budget": {
            "status": lambda core, args, actor: core.budgets.all_limits(),
            "set": lambda core, args, actor: core.budgets.set_limits(str(args.get("scope") or "owner"), str(args.get("ref") or ""), BudgetLimits(**dict(args["limits"])), source="config") or {"scope": args.get("scope") or "owner"},
        },
        "connector": {"names": lambda core, args, actor: core.connectors.names() if core.connectors is not None else []},
        "channels": {
            "list": lambda core, args, actor: {"channel": _need(core.channels, "channels").describe()},
            "chats": lambda core, args, actor: _need(core.channels, "channels").chats(),
            "set": lambda core, args, actor: _need(core.channels, "channels").enable(str(args.get("chat_id") or ""), mirror=args.get("mirror")),
            "test": lambda core, args, actor: _need(core.channels, "channels").test(actor),
        },
        "identity": {
            "whoami": lambda core, args, actor: core.identity.owner().to_dict(),
            "list": lambda core, args, actor: core.identity.list(kind=args.get("kind")),
            "roles": lambda core, args, actor: [role.to_dict() for role in core.roles.for_project(args.get("project_id"))],
        },
        "workspace": {
            "detect": lambda core, args, actor: _need(core.workspace, "workspace").detect(_root(args)),
            "snapshots": lambda core, args, actor: _need(core.workspace, "workspace").list(task_id=args.get("task_id"), root=str(_root(args))),
            "locks": lambda core, args, actor: _need(core.workspace, "workspace").locks(_root(args)),
        },
        "gateway": {
            "describe": lambda core, args, actor: gateway_manager.describe(core),
            "check": lambda core, args, actor: gateway_manager.check(core, url=str(args.get("url") or ""), key=str(args.get("key") or ""), key_env=str(args.get("key_env") or ""), actor=actor),
            "test": lambda core, args, actor: gateway_manager.test_model(core, str(args.get("alias") or "standard"), actor=actor),
            "apply": lambda core, args, actor: gateway_manager.apply(core, dict(args), actor=actor),
            "set_key": lambda core, args, actor: gateway_manager.set_key(core, str(args["name"]), str(args["value"]), actor=actor),
            "remove_key": lambda core, args, actor: gateway_manager.remove_key(core, str(args["name"]), actor=actor),
        },
        "core": {
            "describe": lambda core, args, actor: _core_info(core),
            "restart": _core_restart,
            "stop": _core_stop,
            "daemon_log": _daemon_log,
        },
        "desktop": {
            "describe": lambda core, args, actor: _desktop(core, args, actor, "describe"),
            "open": lambda core, args, actor: _desktop(core, args, actor, "open"),
            "shortcut": lambda core, args, actor: _desktop(core, args, actor, "shortcut"),
            "remove_shortcut": lambda core, args, actor: _desktop(core, args, actor, "remove_shortcut"),
        },
        "doctor": {"run": _doctor},
        "automaton": {"run": _automaton},
    }


async def _eval_run(core: Any, args: dict[str, Any], actor: Actor) -> Any:
    dataset = dataset_named(str(args["dataset"]))
    report = await _need(core.evals, "evals").run(dataset, list(args["variants"]) if args.get("variants") else None, reruns=int(args["reruns"]) if args.get("reruns") else None, by=actor, only=[str(name) for name in args["only"]] if args.get("only") else None)
    return _eval_report(core, report.id)


def _eval_builtin() -> Any:
    return [{"name": PREFIX + name, "title": dataset.name, "track": dataset.track, "cases": len(dataset.cases), "terminal": len(dataset.terminal_cases()), "reruns": dataset.reruns, "holdout": len(dataset.split()[1]), "notes": dataset.notes} for name, dataset in builtin_datasets().items()]


def _eval_report(core: Any, report_id: str) -> dict[str, Any]:
    report = _need(core.evals, "evals").require(report_id)
    return {"report": report, "text": _need(core.evals, "evals").render(report)}


async def _calendar_write(core: Any, args: dict[str, Any], actor: Actor) -> Any:
    _provider, result = await _need(core.calendar, "calendar").write(str(args["action"]), dict(args.get("payload") or {}), args.get("calendar"))
    return {"result": result}


async def _ready(core: Any, args: dict[str, Any], actor: Actor) -> Any:
    root = _root(args)
    plan = _need(core.readiness, "readiness").blueprint(root)
    if plan is None:
        return {"ok": True, "steps": [], "message": "У проекта нет blueprint: проверка не нужна", "blueprint": None}
    ready = await core.readiness.check(root, _ctx(core, args, actor, root), blueprint=plan)
    return {**ready.to_dict(), "blueprint": plan.to_dict()}


def domains() -> list[str]:
    return sorted(operations())


def manifest() -> list[dict[str, Any]]:
    """Формы всех операций для интерфейса (FR-UI-018) — по ``core/admin_manifest.py``."""
    from chebubryator3000.core.admin_manifest import gaps
    from chebubryator3000.core.admin_manifest import manifest as build

    problems = gaps(operations())
    if problems["missing"] or problems["stale"]:  # манифест и таблица расходятся — это ошибка кода, а не состояния
        raise NotFound("Манифест операций разошёлся с таблицей", code="admin.manifest", details=problems)
    return build()


async def call(core: Any, domain: str, operation: str, args: dict[str, Any], *, actor: Actor) -> Any:
    """Выполнить административную операцию в процессе ядра; результат — JSON-примитивы на уровне API."""
    table = operations().get(domain)
    if table is None:
        raise NotFound(f"Неизвестный домен «{domain}»", code="admin.domain", details={"domains": domains()})
    op = table.get(operation)
    if op is None:
        raise NotFound(f"В домене «{domain}» нет операции «{operation}»", code="admin.operation", details={"operations": sorted(table)})
    result = op(core, dict(args), actor)
    if isinstance(result, Awaitable):
        result = await result
    return result


__all__ = ["call", "domains", "manifest", "operations"]
