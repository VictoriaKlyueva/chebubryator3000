"""Работа и взаимодействия: субъекты, проекты, роли, задачи, сессии, вопросы/одобрения, аудит."""

from __future__ import annotations

import asyncio

import pytest

from chebubryator3000.core.errors import HumanOnly, InvalidTransition
from chebubryator3000.core.events import Actor, EventBus, EventLog, SYSTEM_ACTOR
from chebubryator3000.core.identity import IdentityService, ProjectService, Role, RoleService
from chebubryator3000.core.jsonutil import stable_hash
from chebubryator3000.core.interactions import InteractionService, Question, grant_matcher
from chebubryator3000.core.notifications import NotificationService
from chebubryator3000.core.sessions import SessionService
from chebubryator3000.core.storage import open_database
from chebubryator3000.core.tasks import FREE_REQUEST, TaskService, TaskStatus
from chebubryator3000.core.telemetry.audit import AuditLog
from tests.support import async_test, write


def build(isolated_home):
    db = open_database(isolated_home.root / "chebubryator3000.db")
    bus = EventBus()
    events = EventLog(db, bus)
    audit = AuditLog(db)
    identity = IdentityService(db).ensure_defaults("Легион")
    return {
        "db": db,
        "bus": bus,
        "events": events,
        "audit": audit,
        "identity": IdentityService(db),
        "owner": identity,
        "projects": ProjectService(db),
        "roles": RoleService(db),
        "tasks": TaskService(db, events, home=isolated_home, notifications=NotificationService(db, events)),
        "sessions": SessionService(db, events),
        "interactions": InteractionService(db, events, audit),
        "notifications": NotificationService(db, events),
    }


def test_owner_and_agent_principals(isolated_home):
    """Субъекты видов «человек» и «агент»; возможности только человека агенту и гостю недоступны (FR-ROLE-001, FR-ROLE-002)."""
    core = build(isolated_home)
    assert core["owner"].is_owner and core["owner"].is_human
    agent = core["identity"].create_agent("Инженер", key="engineer", profile="engineer")
    assert agent.is_agent and core["identity"].create_agent("Инженер", key="engineer").id == agent.id
    with pytest.raises(HumanOnly):
        agent.require_human("approve_human_gate")
    core["owner"].require_human("approve_human_gate")
    collaborator = core["identity"].create_human("Гость")
    with pytest.raises(HumanOnly) as info:
        collaborator.require_human("delete_audit")
    assert info.value.code == "policy.owner-only"
    assert len(core["identity"].list()) == 4  # владелец, система, агент, участник


def test_project_registration_resolve_and_trust(isolated_home, workdir):
    core = build(isolated_home)
    project = core["projects"].register(workdir)
    assert core["projects"].register(workdir).id == project.id
    sub = workdir / "packages" / "cli"
    sub.mkdir(parents=True)
    assert core["projects"].resolve(sub).id == project.id
    assert not project.trusted and not core["projects"].needs_trust(project)
    write(workdir / "AGENTS.md", "# правила")
    assert core["projects"].needs_trust(project), "чужой AGENTS.md в недоверенной папке требует подтверждения"
    trusted = core["projects"].set_trusted(project.id, True, by="pr_owner")
    assert trusted.trusted and not core["projects"].needs_trust(trusted)


def test_roles_bindings_and_separation(isolated_home, workdir):
    core = build(isolated_home)
    project = core["projects"].register(workdir)
    roles = core["roles"]
    engineer = roles.upsert(Role.from_dict("engineer", {"principal": "agent", "profile": "engineer", "may": ["draft"]}, project_id=project.id))
    reviewer = roles.upsert(Role.from_dict("reviewer", {"principal": "agent", "profile": "reviewer", "separation_from": ["engineer"]}, project_id=project.id))
    roles.upsert(Role.from_dict("author", {"principal": "human", "may": ["approve"]}, project_id=project.id))
    agent_e = core["identity"].create_agent("Э", key="e", profile="engineer")
    agent_r = core["identity"].create_agent("Р", key="r", profile="reviewer")
    human = core["identity"].create_human("Автор")
    roles.bind(project.id, agent_e, engineer)
    roles.bind(project.id, agent_r, reviewer)
    with pytest.raises(HumanOnly):
        roles.bind(project.id, human, engineer)  # роль только для агентов
    assert [r.name for r in roles.roles_of(project.id, agent_e)] == ["engineer"]
    assert roles.independent_reviewer(project.id, agent_e, agent_r)
    assert not roles.independent_reviewer(project.id, agent_e, agent_e)
    roles.bind(project.id, agent_r, engineer)
    assert not roles.independent_reviewer(project.id, agent_e, agent_r), "исполнитель и проверяющий — разные субъекты (I-11)"
    assert not roles.can_take(project.id, agent_e, "bugfix", step="implement"), "без права на шаг субъект его не получает (I-10): «engineer» умеет только «draft»"
    assert roles.can_take(project.id, agent_e, "bugfix", step="draft"), "типы задач не ограничены — роль берёт задачу любого типа на своих шагах"
    roles.upsert(Role.from_dict("dev", {"principal": "agent", "task_kinds": ["bugfix"], "steps": ["implement"]}, project_id=project.id))
    roles.bind(project.id, agent_e, roles.get(project.id, "dev"))
    assert roles.can_take(project.id, agent_e, "bugfix", step="implement") and not roles.can_take(project.id, agent_e, "bugfix", step="review")


def test_task_lifecycle_requires_gate(isolated_home):
    """Жизненный цикл задачи по диаграмме состояний: недопустимые переходы отклоняются, «Выполнена» — только через пройденный гейт (FR-TASK-003, FR-FLOW-004)."""
    core = build(isolated_home)
    owner = core["owner"].actor()
    agent = Actor("agent", "pr_a", "Агент")
    session = core["sessions"].create(title="t")
    task = core["tasks"].create(goal="исправить баг", session_id=session.id, actor=owner, kind="bugfix")
    assert task.status == TaskStatus.CREATED and not task.hidden
    with pytest.raises(InvalidTransition):
        core["tasks"].transition(task.id, TaskStatus.DONE, owner, session_id=session.id)
    running = core["tasks"].start(task.id, agent, session_id=session.id)
    assert running.status == TaskStatus.IN_PROGRESS
    with pytest.raises(InvalidTransition) as info:
        core["tasks"].transition(task.id, TaskStatus.DONE, agent, session_id=session.id)
    assert info.value.code == "task.invalid-transition"
    proposed, changeset = core["tasks"].propose(task.id, agent, session_id=session.id, report="готово", diff_ref="diff://1")
    assert proposed.status == TaskStatus.PROPOSED and changeset.status == "proposed"
    with pytest.raises(InvalidTransition) as no_gate:
        core["tasks"].transition(task.id, TaskStatus.DONE, agent, session_id=session.id)
    assert no_gate.value.code == "task.gate-required", "self-report агента статус не меняет (I-03)"
    result = core["tasks"].apply_gate_result(task.id, passed=False, verifier={"type": "command", "run": "pytest"}, actor=SYSTEM_ACTOR, session_id=session.id, max_rework=2)
    assert result.status == TaskStatus.REWORK
    core["tasks"].transition(task.id, TaskStatus.IN_PROGRESS, agent, session_id=session.id)
    core["tasks"].propose(task.id, agent, session_id=session.id, report="готово 2")
    blocked = core["tasks"].apply_gate_result(task.id, passed=False, verifier={"type": "command"}, actor=SYSTEM_ACTOR, session_id=session.id, max_rework=2)
    assert blocked.status == TaskStatus.BLOCKED, "исчерпание попыток — блокируется человеком"
    with pytest.raises(HumanOnly):
        core["tasks"].transition(task.id, TaskStatus.IN_PROGRESS, agent, session_id=session.id)
    core["tasks"].transition(task.id, TaskStatus.IN_PROGRESS, owner, session_id=session.id, reason="человек: продолжить")
    core["tasks"].propose(task.id, agent, session_id=session.id)
    done = core["tasks"].apply_gate_result(task.id, passed=True, verifier={"type": "command", "run": "pytest"}, actor=SYSTEM_ACTOR, session_id=session.id)
    assert done.status == TaskStatus.DONE
    kinds = [e.payload.get("action") for e in core["events"].for_task(task.id, types=("task",))]
    assert "gate_passed" in kinds and "human_continue" in kinds and "attempts_exhausted" in kinds, "переходы журналируются"


def test_free_request_hidden_and_queue(isolated_home):
    """Свободный запрос — скрытая задача «вопрос — ответ»: единый учёт, трассировка, бюджет (FR-TASK-012); общая очередь — свободные скрыты, доска по статусам (FR-TASK-002)."""
    core = build(isolated_home)
    owner = core["owner"].actor()
    session = core["sessions"].create(title="s")
    free = core["tasks"].create(goal="как дела?", session_id=session.id, actor=owner)
    visible = core["tasks"].create(goal="сделать фичу", session_id=session.id, actor=owner, kind="feature")
    assert free.hidden and free.kind == FREE_REQUEST and not visible.hidden
    assert [t.id for t in core["tasks"].list()] == [visible.id], "свободные запросы скрыты из доски"
    assert len(core["tasks"].list(hidden=None)) == 2
    board = core["tasks"].board()
    assert board["created"] and free.id not in [t["id"] for t in board["created"]]
    assert core["notifications"].list(kind="task_assigned") == [], "задача агента и скрытый запрос — без уведомления о назначении"


def test_human_tasks_get_a_queue_and_a_notification(isolated_home):
    """Задачи человека (FR-TASK-007): очередь по исполнителю (FR-TASK-002), уведомление при назначении без активной сессии (FR-UI-006), завершение через те же гейты."""
    core = build(isolated_home)
    owner, agent = core["owner"].actor(), Actor("agent", "pr_chebubryator3000", "chebubryator3000")
    mine = core["tasks"].create(goal="Проверить отчёт", session_id="", actor=agent, kind="review", assignee=(None, "human", "pr_owner"))
    other = core["tasks"].create(goal="Согласовать смету", session_id="", actor=agent, kind="approval", assignee=(None, "human", "pr_alice"))
    notes = core["notifications"].list(kind="task_assigned")
    assert [note.task_id for note in notes] == [other.id, mine.id] and "Проверить отчёт" in notes[-1].text and notes[-1].data["assignee_id"] == "pr_owner"
    assert [t.id for t in core["tasks"].list(hidden=False, assignee_id="pr_owner")] == [mine.id] and [t.id for t in core["tasks"].list(hidden=False, assignee_id="pr_alice")] == [other.id]
    core["tasks"].update(other.id, agent, assignee_kind="human", assignee_id="pr_owner", priority="high")  # переназначение — новое уведомление
    core["tasks"].update(other.id, agent, assignee_kind="human", assignee_id="pr_owner", priority="low")  # тот же исполнитель — нет
    core["tasks"].update(other.id, agent, assignee_kind="agent", assignee_id=None)  # возврат агенту — нет
    assert len(core["notifications"].list(kind="task_assigned")) == 3
    assert [t.id for t in core["tasks"].list(hidden=False, assignee_id="pr_owner")] == [mine.id]

    core["tasks"].add_comment(mine.id, "Проверь второй раздел", agent)  # обсуждение задачи: участникам — уведомление (FR-TEAM-005)
    core["tasks"].add_comment(mine.id, "Уже проверяю", owner)  # исполнитель комментирует сам — уведомления нет
    talk = core["notifications"].list(kind="task_comment")
    assert [note.task_id for note in talk] == [mine.id] and "Проверь второй раздел" in talk[0].text and talk[0].data["author"]["id"] == "pr_chebubryator3000"

    core["tasks"].start(mine.id, owner)
    proposed = core["tasks"].transition(mine.id, TaskStatus.PROPOSED, owner, detail={"artifact": "report.pdf"})  # человек завершил задачу с артефактом
    assert proposed.status == TaskStatus.PROPOSED
    with pytest.raises(InvalidTransition) as no_gate:
        core["tasks"].transition(mine.id, TaskStatus.DONE, owner)
    assert no_gate.value.code == "task.gate-required", "Финиш без проверки — не «Выполнена» (I-03): гейты те же, что у агента"
    done = core["tasks"].apply_gate_result(mine.id, passed=True, verifier={"type": "command", "run": "pytest"}, actor=SYSTEM_ACTOR)
    assert done.status == TaskStatus.DONE


def test_criteria_are_held_out(isolated_home):
    """Критерии приёмки — в held-out копии, недоступной агенту на запись; меняет только человек или процесс поправки (FR-TASK-011)."""
    core = build(isolated_home)
    owner = core["owner"].actor()
    agent = Actor("agent", "pr_a", "Агент")
    session = core["sessions"].create()
    task = core["tasks"].create(goal="фича", session_id=session.id, actor=owner, kind="feature")
    criteria = [{"description": "тест проходит", "verifier": {"type": "command", "run": "pytest -q"}, "witness": {"pass": "x", "fail": "y"}}]
    with pytest.raises(HumanOnly):
        core["tasks"].set_criteria(task.id, criteria, agent, session_id=session.id)
    saved = core["tasks"].set_criteria(task.id, criteria, owner, session_id=session.id)
    assert saved[0].held_out_ref == f"heldout://{task.id}"
    path = isolated_home.root / "heldout" / f"{task.id}.json"
    assert path.exists() and path.read_text("utf-8").startswith("[")
    assert core["tasks"].require(task.id).status == TaskStatus.CLARIFIED
    amendment = core["tasks"].propose_criteria_amendment(task.id, [{"description": "ослаблено"}], agent, session_id=session.id)
    with pytest.raises(HumanOnly):
        core["tasks"].apply_criteria_amendment(task.id, amendment, agent, session_id=session.id)
    core["tasks"].apply_criteria_amendment(task.id, amendment, owner, session_id=session.id)
    assert core["tasks"].criteria(task.id)[0].description == "ослаблено"


def test_decomposition_dependencies_aggregate(isolated_home):
    core = build(isolated_home)
    owner = core["owner"].actor()
    session = core["sessions"].create()
    parent = core["tasks"].create(goal="эпик", session_id=session.id, actor=owner, kind="epic")
    a, b = core["tasks"].decompose(
        parent.id,
        owner,
        session_id=session.id,
        mode="model",
        children=[{"goal": "a"}, {"goal": "b", "blocked_by": []}],
    )
    core["tasks"].add_dependency(b.id, a.id)
    assert core["tasks"].require(parent.id).status == TaskStatus.PLANNED
    assert not core["tasks"].is_ready(b.id) and core["tasks"].is_ready(a.id)
    assert core["tasks"].aggregate_status(parent.id) == TaskStatus.IN_PROGRESS
    for child in (a, b):
        core["tasks"].transition(child.id, TaskStatus.CANCELLED, owner, session_id=session.id)
    assert core["tasks"].aggregate_status(parent.id) == TaskStatus.FAILED
    assert core["tasks"].children(parent.id)[0].parent_id == parent.id


@async_test
async def test_question_from_any_channel_and_timeout(isolated_home):
    core = build(isolated_home)
    owner = core["owner"].actor()
    session = core["sessions"].create()
    service = core["interactions"]

    async def answer_later():
        await asyncio.sleep(0.05)
        await asyncio.to_thread(service.pending)  # запрос виден из другого канала
        await asyncio.to_thread(service.answer, pending[0].id, {"answers": ["Вариант Б", "свободный текст"]}, by=owner, interface="web")

    sub = core["bus"].subscribe(lambda e: e.type == "interaction")
    task = asyncio.create_task(
        service.ask_question(
            session.id,
            questions=[Question("Формат", "Какой формат?", ["Вариант А", "Вариант Б"]), Question("Детали", "Что ещё?", free_text=True)],
            run_id="run_1",
            actor=Actor("agent", "pr_a"),
            interface="cli",
        )
    )
    await asyncio.sleep(0.01)
    pending = await asyncio.to_thread(service.pending)
    assert len(pending) == 1 and pending[0].interface == "cli"
    await answer_later()
    answers = await task
    assert [a["text"] for a in answers] == ["Вариант Б", "свободный текст"]
    assert core["bus"]._subs and sub.queue.qsize() >= 2
    message = core["events"].list(session.id, types=("message",))[-1]
    assert message.payload["role"] == "user" and message.payload["origin"] == "human", "ответ — сообщение человека с типизированной ролью"
    assert service.pending() == []
    # таймаут: применяются значения по умолчанию
    late = await service.ask_question(session.id, questions=[Question("Цвет", "Какой цвет?", ["синий", "красный"], default="синий")], run_id="run_2", actor=Actor("agent", "pr_a"), timeout_s=0.05)
    assert late[0]["text"] == "синий"


def test_question_validation():
    with pytest.raises(ValueError):
        Question("x", "q", ["один"]).validate()
    with pytest.raises(ValueError):
        Question("x", "q").validate()
    assert Question("x", "q", free_text=True).validate() is None


@async_test
async def test_approval_rejects_agent_answer_then_accepts_human(isolated_home):
    """Одобрение агентом отклоняется, человеком — принимается (FR-ROLE-007, FR-ROLE-002)."""
    core = build(isolated_home)
    owner = core["owner"].actor()
    session = core["sessions"].create()
    service = core["interactions"]
    action = {"tool": "shell", "args": {"command": "rm -rf build"}}
    seen: dict = {}

    async def respond():
        await asyncio.sleep(0.02)
        pending = await asyncio.to_thread(service.pending)
        seen["hash"] = pending[0].action_hash
        assert pending[0].payload["action"] == action
        with pytest.raises(HumanOnly):
            await asyncio.to_thread(service.answer, pending[0].id, {"decision": "allow"}, by=Actor("agent", "pr_a"), interface="cli")
        await asyncio.to_thread(service.answer, pending[0].id, {"decision": "allow", "comment": "можно"}, by=owner, interface="web")

    decision, _ = await asyncio.gather(
        service.request_approval(session.id, action=action, reason="удаление", run_id="run_1", actor=Actor("agent", "pr_a"), interface="cli"),
        respond(),
    )
    assert decision["decision"] == "allow" and decision["by"]["kind"] == "human" and decision["comment"] == "можно"
    assert core["audit"].approvals_for(seen["hash"])[0]["actor"]["id"] == owner.id, "одобрение находит своего автора-человека"
    assert seen["hash"] != stable_hash({**action, "args": {"command": "rm -rf build && rm -rf dist"}}), "изменение аргументов требует нового одобрения"


@async_test
async def test_approval_allow_session_grant_and_timeout_deny(isolated_home):
    core = build(isolated_home)
    owner = core["owner"].actor()
    session = core["sessions"].create()
    service = core["interactions"]
    action = {"tool": "shell", "args": {"command": "git push origin main"}}

    async def allow_for_session():
        await asyncio.sleep(0.02)
        pending = await asyncio.to_thread(service.pending)
        await asyncio.to_thread(service.answer, pending[0].id, {"decision": "allow_session"}, by=owner, interface="web")

    decision, _ = await asyncio.gather(
        service.request_approval(session.id, action=action, reason="push", run_id="run_1", actor=Actor("agent", "pr_a")),
        allow_for_session(),
    )
    assert decision["decision"] == "allow_session"
    assert service.grants.matches(session.id, "shell", grant_matcher(action)).id == owner.id
    assert service.grants.matches(session.id, "fs_write", "*") is None, "грант не переносится на другой инструмент"
    assert service.grants.clear(session.id) == 1
    denied = await service.request_approval(
        session.id, action={"tool": "shell", "args": {"command": "rm -rf /"}}, reason="опасно", run_id="run_1", actor=Actor("agent", "pr_a"), timeout_s=0.05
    )
    assert denied["decision"] == "deny", "таймаут одобрения — отказ"
    assert core["audit"].find(action="approval.denied")


@async_test
async def test_checklist_requires_all_required_items(isolated_home):
    """Чек-лист — ручная валидация: обязательные пункты, атрибуция ответа (FR-FW-019)."""
    core = build(isolated_home)
    owner = core["owner"].actor()
    session = core["sessions"].create()
    service = core["interactions"]
    items = [{"text": "A", "required": True}, {"text": "B", "required": False}, {"text": "C", "required": True}]

    async def respond():
        await asyncio.sleep(0.02)
        pending = await asyncio.to_thread(service.pending)
        with pytest.raises(HumanOnly):
            await asyncio.to_thread(service.answer, pending[0].id, {"decision": "approve"}, by=Actor("agent", "pr_a"))
        await asyncio.to_thread(service.answer, pending[0].id, {"decision": "approve", "items": [{"id": 0, "checked": True}, {"id": 2, "checked": False}]}, by=owner)

    result, _ = await asyncio.gather(service.request_checklist(session.id, items=items, run_id="run_1", actor=Actor("agent", "pr_a")), respond())
    assert result["decision"] == "reject" and result["missing_required"] == [2] and not result["passed"]
    assert result["by"]["kind"] == "human"


def test_audit_append_only_and_owner_purge(isolated_home):
    """Аудит append-only; удалить его может только владелец (FR-OBS-006, FR-ROLE-002)."""
    core = build(isolated_home)
    audit = core["audit"]
    audit.record("framework.installed", actor=SYSTEM_ACTOR, object="fw_x", detail={"scope": "project"})
    with pytest.raises(Exception):
        core["db"].execute("DELETE FROM audit")
    collaborator = core["identity"].create_human("Гость")
    with pytest.raises(HumanOnly):
        audit.purge(9_999_999_999, collaborator)
    result = audit.purge(9_999_999_999, core["owner"])
    assert result["deleted"] == 1 and audit.count() == 1 and audit.find()[0]["action"] == "audit.purged"
    with pytest.raises(Exception):
        core["db"].execute("UPDATE audit SET action = 'x'")


def test_sessions_pin_frameworks_and_notifications(isolated_home):
    """Сессия фиксирует действующие фреймворки; уведомление читается и квитируется из любого канала (FR-FW-012, FR-UI-006)."""
    core = build(isolated_home)
    sessions = core["sessions"]
    session = sessions.create(title="разговор")
    assert sessions.get(session.id).status == "active"
    sessions.pin_frameworks(session.id, [{"framework_id": "fw_a", "version": "1.0.0"}])
    assert sessions.get(session.id).frameworks[0]["framework_id"] == "fw_a"
    notice = [e for e in sessions.history(session.id) if e.payload.get("kind") == "frameworks_changed"]
    assert notice and notice[0].payload["after"][0]["version"] == "1.0.0"
    note = core["notifications"].notify("task_done", "Задача выполнена", task_id="tsk_1")
    assert core["notifications"].list(unread=True)[0].id == note.id
    core["notifications"].ack(note.id, core["owner"].actor(), "web")
    assert core["notifications"].get(note.id).ack["by"]["id"] == core["owner"].id
    assert core["notifications"].list(unread=True) == []
    assert [e.payload.get("kind") for e in core["events"].list(session.id)] == ["frameworks_changed"]  # журнал сессии — только её события
    assert [e.type for e in core["events"].list("")][-1] == "notification"


def test_a_changeset_is_reviewed_and_integrated_by_the_same_rules_for_everyone(isolated_home):
    """FR-TEAM-004: предложение изменений проходит ревью и интеграцию одними правилами — сделал его человек или агент."""
    core = build(isolated_home)
    owner = core["owner"].actor()
    task = core["tasks"].create(goal="правка", session_id="s", actor=owner, kind="feature")
    core["tasks"].start(task.id, owner, session_id="s")
    human_made, changeset = core["tasks"].propose(task.id, owner, session_id="s", report="правка владельца")
    assert human_made.status == TaskStatus.PROPOSED and changeset.author.kind == "human" and changeset.status == "proposed"
    core["tasks"].set_changeset_status(changeset.id, "approved", review={"by": owner.to_dict()})
    assert core["tasks"].changeset(changeset.id).status == "approved" and core["tasks"].changeset(changeset.id).review == {"by": owner.to_dict()}  # ревью — с атрибуцией
    core["tasks"].set_changeset_status(changeset.id, "integrated")
    assert core["tasks"].changeset(changeset.id).status == "integrated"
