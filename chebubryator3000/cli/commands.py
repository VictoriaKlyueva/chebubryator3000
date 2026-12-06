"""Команды ``chebubryator3000`` помимо диалога: сессии, задачи, ожидающие запросы, уведомления, наблюдаемость, разговор.
Каждая команда — короткая функция над контрактом ядра; ``--json`` отдаёт те же данные машиной."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from chebubryator3000.cli.chat import MODES, MODE_TITLES
from chebubryator3000.cli.render import IO, money, num, short, table, when

Render = Callable[[Any], str]


def rows(columns: list[tuple[str, str]], *, width: int = 60) -> Render:
    return lambda value: table(value if isinstance(value, list) else [value], columns, width=width)


def pretty(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=str)[:6000]


def note(pick: Callable[[Any], str]) -> Render:
    return lambda value: pick(value)


def history(events: list[dict[str, Any]]) -> str:
    """Журнал сессии для чтения: реплики, инструменты, решения человека и модели, заметки."""
    out: list[str] = []
    for event in events:
        payload = event.get("payload") or {}
        kind = payload.get("kind")
        if event["type"] == "message":
            who = {"human": "вы", "assistant": "chebubryator3000", "notice": "·", "instruction": "инструкция", "memory_recall": "память"}.get(kind, kind)
            out.append(f"[{when(event.get('time'))}] {who}: {' '.join(str(payload.get('text') or '').split())[:400]}")
        elif event["type"] == "tool_call":
            for call in payload.get("calls") or []:
                out.append(f"    › {call.get('name')} {short(json.dumps(call.get('args'), ensure_ascii=False), 100)}")
        elif event["type"] == "tool_result":
            out.append(f"      {'✓' if payload.get('ok', True) else '✗'} {short(payload.get('text'), 160)}")
        elif event["type"] == "decision" and payload.get("decider") in ("human", "model"):
            out.append(f"    · {payload.get('point')}: {payload.get('action')} ({payload.get('decider')})")
        elif event["type"] == "notice":
            out.append(f"    · {short(payload.get('text'), 160)}")
    return "\n".join(out) if out else "(пусто)"


class Context:
    """Связка команды: ядро, разобранные аргументы, вывод."""

    def __init__(self, core: Any, ns: Any, io: IO) -> None:
        self.core, self.ns, self.io = core, ns, io

    def show(self, value: Any, render: Render | None = None) -> int:
        """Скрипту — JSON, человеку — ``render``."""
        self.io.data(value, lambda: self.io.line((render or pretty)(value)))
        return 0


async def status(ctx: Context) -> int:
    s = await ctx.core.status(wait=True)
    sandbox, gateway = s.get("sandbox") or {}, s.get("gateway") or {}
    return ctx.show(s, lambda _: "\n".join([
        f"chebubryator3000 v{s.get('version')} · pid {s.get('pid')} · домашний каталог: {s.get('home')}",
        f"шлюз: {'работает' if gateway.get('ok') else 'недоступен'} ({gateway.get('url')}) · модель по умолчанию: {gateway.get('alias')}",
        f"песочница: {'готова' if sandbox.get('sandbox_available') else 'недоступна'} ({sandbox.get('sandbox_level')}, изоляция {sandbox.get('isolation')})",
        f"планировщик: {'идёт' if (s.get('scheduler') or {}).get('running') else 'стоит'} · ожидают ответа: {s.get('pending')} · непрочитанных уведомлений: {s.get('notifications_unread')}",
        f"работает {num(s.get('uptime_s'))} с",
    ]))


async def dashboard(ctx: Context) -> int:
    data = await ctx.core.dashboard(days=int(ctx.ns.days))
    usage = data.get("usage") or {}
    today, totals = usage.get("today") or {}, usage.get("totals") or {}
    return ctx.show(data, lambda _: "\n".join(
        [f"расход за {usage.get('days', ctx.ns.days)} дн.: ${money(totals.get('cost'))} · {num(totals.get('tokens'))} ток. · вызовов {num(totals.get('calls'))} · сегодня ${money(today.get('cost'))} · {num(today.get('tokens'))} ток."]
        + [f"  {row.get('day') or row.get('date') or '?'}: ${money(row.get('cost'))} · {num(row.get('tokens'))} ток." for row in (usage.get("by_day") or [])[:14]]
        + ["задачи: " + (", ".join(f"{key} — {value}" for key, value in (data.get("tasks") or {}).items()) or "нет"), "бюджеты: " + (", ".join(str(item.get("describe") or item.get("scope")) for item in data.get("budgets") or []) or "не заданы")]
    ))


async def sessions_list(ctx: Context) -> int:
    items = await ctx.core.list_sessions(status=None if ctx.ns.all else "active", limit=ctx.ns.limit)
    return ctx.show(items, lambda value: table([{"сессия": row.get("title") or "без названия", "id": row["id"], "режим": MODE_TITLES.get(row.get("mode"), row.get("mode")), "ход": "прерван" if row.get("interrupted") else "идёт" if row.get("busy") else "", "запросы": row.get("pending") or "", "создана": when(row.get("created_at")), "папка": row.get("cwd") or ""} for row in value], [("сессия", "сессия"), ("режим", "режим"), ("ход", "ход"), ("запросы", "запросы"), ("создана", "создана"), ("id", "id"), ("папка", "папка")]))


async def sessions_show(ctx: Context) -> int:
    return ctx.show(await ctx.core.history(ctx.ns.id, after=int(ctx.ns.after or 0), raw=bool(ctx.ns.raw)), history)


async def sessions_new(ctx: Context) -> int:
    mode = MODES.get(ctx.ns.mode, ctx.ns.mode) if ctx.ns.mode else "default"
    session = await ctx.core.create_session(cwd=ctx.ns.cwd or "", title=ctx.ns.title or "", interface="cli", mode=mode)
    return ctx.show(session, lambda s: f"сессия {s['id']} · папка {s.get('cwd')} · режим {MODE_TITLES.get(s['mode'], s['mode'])}")


async def sessions_mode(ctx: Context) -> int:
    session = await ctx.core.set_mode(ctx.ns.id, MODES.get(ctx.ns.mode, ctx.ns.mode), interface="cli")
    return ctx.show(session, lambda s: f"режим: {MODE_TITLES.get(s['mode'], s['mode'])}")


async def pending(ctx: Context) -> int:
    return ctx.show(await ctx.core.pending(ctx.ns.session), rows([("id", "id"), ("type", "вид"), ("title", "запрос"), ("interface", "канал"), ("state", "состояние")]))


async def wait_pending(ctx: Context) -> int:
    return ctx.show(await ctx.core.wait_pending(ctx.ns.session, timeout_s=float(ctx.ns.timeout)), lambda it: f"{it['id']} [{it['type']}] {it.get('title')}")


DECISIONS = {"разрешить": "allow", "allow": "allow", "y": "allow", "да": "allow", "отклонить": "deny", "deny": "deny", "n": "deny", "нет": "deny", "session": "allow_session", "на сессию": "allow_session"}


async def approve(ctx: Context) -> int:
    asked = (ctx.ns.decision or "allow").lower()
    decision = DECISIONS.get(asked, asked)
    item = await ctx.core.approve(ctx.ns.id, decision, comment=ctx.ns.comment or "", interface="cli")
    return ctx.show(item, lambda it: f"{it['id']}: {it['state']} {json.dumps(it.get('answer'), ensure_ascii=False)}")


async def answer(ctx: Context) -> int:
    item = await ctx.core.answer(ctx.ns.id, {"answers": [{"text": " ".join(ctx.ns.text)}]}, interface="cli")
    return ctx.show(item, lambda it: f"{it['id']}: {it['state']}")


async def tasks_list(ctx: Context) -> int:
    items = await ctx.core.list_tasks(status=ctx.ns.status, limit=ctx.ns.limit, hidden=bool(ctx.ns.all), assignee=ctx.ns.assignee or None)
    return ctx.show(items, lambda value: table([{"статус": row.get("status"), "задача": row.get("title") or row.get("goal"), "id": row["id"], "сессия": row.get("session_id") or ""} for row in value], [("статус", "статус"), ("задача", "задача"), ("id", "id"), ("сессия", "сессия")], width=70))


async def tasks_new(ctx: Context) -> int:
    """Поставить задачу; с ``--parent`` — подзадача: человек разбивает задачу сам (FR-FLOW-006)."""
    task = await ctx.core.create_task(ctx.ns.goal, title=ctx.ns.title or "", session_id=ctx.ns.session or "", priority=ctx.ns.priority, assignee=ctx.ns.assignee or "", parent=ctx.ns.parent or "", role=ctx.ns.role or "")
    return ctx.show(task, lambda t: f"задача {t['id']} · статус {t['status']}" + (f" · подзадача {t['parent_id']}" if t.get("parent_id") else "") + (f" · исполнителю {t['assignee_id']}" if t.get("assignee_kind") == "human" else "") + (f" · роль {t['assignee_role']}" if t.get("assignee_role") else ""))


async def tasks_assign(ctx: Context) -> int:
    """Назначить задачу человеку (пустой ``--assignee`` — вернуть агенту); человеку приходит уведомление (FR-TASK-007)."""
    return ctx.show(await ctx.core.update_task(ctx.ns.id, assignee=ctx.ns.assignee or ""), lambda t: f"{t['id']}: {'человеку ' + (t.get('assignee_id') or '') if t.get('assignee_kind') == 'human' else 'агенту'}")


async def tasks_show(ctx: Context) -> int:
    return ctx.show(await ctx.core.get_task(ctx.ns.id), lambda t: "\n".join([f"{t['id']} · {t.get('title') or t.get('goal')} · {t['status']}"] + [f"подзадача {s['id']} · {s['status']} · {s['title']}" for s in t.get("subtasks") or []] + [f"цель: {t.get('goal')}"] + [f"критерий: {c.get('description')}" for c in t.get("criteria") or []] + [f"комментарий: {short(c.get('body'), 160)}" for c in t.get("comments") or []]))


async def tasks_move(ctx: Context) -> int:
    return ctx.show(await ctx.core.transition_task(ctx.ns.id, ctx.ns.status, reason=ctx.ns.reason or ""), lambda t: f"{t['id']}: {t['status']}")


async def tasks_comment(ctx: Context) -> int:
    await ctx.core.comment_task(ctx.ns.id, " ".join(ctx.ns.body))
    return ctx.show({"task": ctx.ns.id, "commented": True}, lambda _: "комментарий добавлен")


async def notifications(ctx: Context) -> int:
    return ctx.show(await ctx.core.notifications(unread=None if ctx.ns.all else True, limit=ctx.ns.limit), rows([("id", "id"), ("kind", "вид"), ("text", "текст"), ("created_at", "время")]))


async def notifications_send(ctx: Context) -> int:
    return ctx.show(await ctx.core.notify(ctx.ns.kind, ctx.ns.text, session_id=ctx.ns.session), lambda n: f"уведомление {n['id']}")


async def why(ctx: Context, session: str, tool: str = "", args: str = "") -> int:
    if tool:  # «пустило бы правило?» — без вызова модели и без записи в журнал
        return ctx.show(await ctx.core.admin("rule", "check", {"session_id": session, "tool": tool, "args": json.loads(args) if args else {}}), pretty)
    return ctx.show(await ctx.core.why(session), lambda w: str(w.get("text") or pretty(w)))


async def rules(ctx: Context) -> int:
    return ctx.show(await ctx.core.rules(ctx.ns.session, tool=ctx.ns.tool), rows([("effect", "эффект"), ("tools", "инструменты"), ("source", "источник"), ("title", "название"), ("priority", "приоритет")]))


async def conversation(ctx: Context, action: str, session: str, turns: Any = None, title: str = "") -> int:
    core = ctx.core
    if action == "undo":
        return ctx.show(await core.rewind(session, int(turns or 1)), lambda r: f"отмотано ходов: {r.get('turns')} · журнал цел · файлы не тронуты")
    if action == "retry":
        return ctx.show(await core.retry(session, interface="cli"), lambda r: f"новый ход {r['run_id']}\n{r.get('text') or ''}")
    if action == "branch":
        return ctx.show(await core.branch(session, title=title), lambda s: f"ветка: сессия {s['id']} «{s.get('title')}»")
    return ctx.show(await core.turns(session), rows([("index", "№"), ("text", "сообщение")]))


__all__ = ["Context", "history", "note", "pretty", "rows"]
