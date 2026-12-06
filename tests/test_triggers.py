"""Входящие события и триггеры (FR-AST-005, FR-TEAM-011): вебхук с подписью (HMAC) и дедупликацией, опрос GitHub и
JQL Jira, «новый issue → задача», 429 с ``Retry-After``, запуск агента по событию — только если разрешил владелец."""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

import pytest
from aiohttp import web

from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.sandbox import LocalRuntime
from chebubryator3000.core.tasks import TaskStatus
from chebubryator3000.core.timeutil import now
from chebubryator3000.core.triggers import TriggerError, signature_ok
from tests.support import async_test
from tests.test_gateway import CATALOG
from tests.test_loop import OWNER, finish

SECRET = "shared-secret"
DAY = "2026-12-01T00:00:00Z"


def signed(body: bytes, secret: str = SECRET, *, sha1: bool = False, header: str = "X-Hub-Signature") -> dict[str, str]:
    digest = hmac.new(secret.encode(), body, hashlib.sha1 if sha1 else hashlib.sha256).hexdigest()
    return {header: ("sha1=" if sha1 else "sha256=") + digest}


class Hub:
    """Подставные GitHub и Jira на одном сервере: issues по ``since``, поиск по JQL, режим 429."""

    def __init__(self) -> None:
        self.issues: list[dict[str, Any]] = []
        self.jira: list[dict[str, Any]] = []
        self.calls: list[dict[str, Any]] = []
        self.limited = False
        self.auth: list[str] = []
        self.url = ""
        self._runner: Any = None

    async def handle(self, request: Any) -> Any:
        self.auth.append(request.headers.get("Authorization") or "")
        if self.limited:
            return web.Response(status=429, headers={"Retry-After": "1"}, text="slow down")
        if request.path == "/repos/o/r/issues":
            self.calls.append({"since": request.query.get("since")})
            since = str(request.query.get("since") or "")
            return web.json_response([item for item in self.issues if str(item.get("updated_at") or "") >= since])
        if request.path == "/rest/api/2/search":
            body = json.loads(await request.text() or "{}")
            self.calls.append({"jql": str(body.get("jql") or "")})
            return web.json_response({"issues": self.jira})
        return web.HTTPNotFound()

    async def start(self) -> str:
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self.handle)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self._runner = runner
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"  # type: ignore[attr-defined]
        return self.url

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()


def issue(number: int, title: str, labels: list[str] | None = None, *, created: str = "2026-12-02T10:00:00Z", updated: str = "2026-12-02T10:00:00Z", pull: bool = False) -> dict[str, Any]:
    item: dict[str, Any] = {"id": 1000 + number, "number": number, "title": title, "state": "open", "html_url": f"https://github/o/r/issues/{number}", "labels": [{"name": name} for name in labels or []], "user": {"login": "octo"}, "body": f"Текст issue #{number}", "created_at": created, "updated_at": updated}
    if pull:
        item["pull_request"] = {"url": "https://api/pull"}
    return item


def jira_issue(key: str, title: str, *, created: str, updated: str) -> dict[str, Any]:
    return {"id": key[-2:], "key": key, "fields": {"summary": title, "status": {"name": "Open"}, "created": created, "updated": updated}}


async def make(home: Any, connectors: dict[str, Any], *replies: dict[str, Any], secrets: dict[str, str] | None = None) -> tuple[CoreServices, gw.MockGateway]:
    server = gw.MockGateway(embed_dim=32)
    url = await server.start()
    server.enqueue(*replies)
    data: dict[str, Any] = {"gateway": {"url": url, "autostart": False, "retries": 0, "backoff_s": 0.0, "timeout_s": 30.0}, "connectors": connectors}
    core = CoreServices.create(CoreConfig.from_dict(data, home=home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG))
    for name, value in (secrets or {}).items():
        core.secrets.set(name, value)
    return core, server


# --- подпись и разбор ----------------------------------------------------------------------------------------------------


def test_signature_is_verified_for_sha256_and_sha1_and_never_without_a_header():
    body = b'{"a": 1}'
    assert signature_ok(SECRET, body, signed(body)) and signature_ok(SECRET, body, signed(body, sha1=True))
    assert signature_ok(SECRET, body, {"x-hub-signature-256": "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()})  # имя заголовка без учёта регистра
    assert not signature_ok(SECRET, body, {"X-Hub-Signature": "sha256=" + "0" * 64}) and not signature_ok(SECRET, body, {}) and not signature_ok(SECRET, body, signed(body, "other"))
    assert not signature_ok(SECRET, body + b" ", signed(body))  # тело изменено после подписи


# --- вебхук Jira ---------------------------------------------------------------------------------------------------------


@async_test
async def test_webhook_requires_a_signature_and_a_redelivery_creates_no_duplicate(isolated_home, workdir):
    core, server = await make(isolated_home, {"jira": {"base_url": "https://jira.test", "project": "SDD", "inbound": {"webhook_secret": "JIRA_HOOK", "events": ["issue_created", "comment_created"], "cwd": str(workdir)}}}, secrets={"JIRA_HOOK": SECRET})
    try:
        created = {"webhookEvent": "jira:issue_created", "issue": {"id": "101", "key": "SDD-12", "fields": {"summary": "Тёмное оформление", "status": {"name": "Open"}, "updated": "2026-12-03T10:00:00.000+0000"}}, "user": {"displayName": "Инженер"}}
        body = json.dumps(created, ensure_ascii=False).encode("utf-8")
        for headers, code in (({"X-Hub-Signature": "sha256=" + "0" * 64}, "trigger.unauthorized"), ({}, "trigger.unauthorized")):
            with pytest.raises(TriggerError) as error:
                await core.triggers.webhook("jira", headers, body)
            assert error.value.code == code
        assert [record["action"] for record in core.audit.find(action="trigger.rejected")] == ["trigger.rejected", "trigger.rejected"]  # каждая попытка — в аудит

        first = await core.triggers.webhook("jira", {**signed(body), "X-Atlassian-Webhook-Identifier": "delivery-1"}, body)
        task = core.tasks.get(first["task"])
        event = core.triggers.list()[0]
        assert first["status"] == "accepted" and first["kind"] == "issue_created" and task.trigger == {"kind": "event", "source": "jira", "event": "issue_created", "key": "SDD-12", "url": "https://jira.test/browse/SDD-12", "id": event.id}  # источник записан (FR-TASK-005)
        assert not task.hidden and task.status == TaskStatus.CREATED and task.created_by_kind == "trigger" and task.meta == {"jira": {"key": "SDD-12", "url": "https://jira.test/browse/SDD-12"}, "inbound": event.id}
        assert "SDD-12 — Тёмное оформление" in task.goal and "Инженер" in task.goal and "<untrusted-content" not in task.goal  # без текста события маркировка не нужна
        note = core.notifications.list(kind="inbound")[0]
        assert note.task_id == task.id and "Создана задача" in note.text and note.delivered_to == ["web"]

        again = await core.triggers.webhook("jira", {**signed(body, sha1=True), "X-Atlassian-Webhook-Identifier": "delivery-2"}, body)
        assert again["status"] == "duplicate" and len(core.triggers.list()) == 1 and len(core.tasks.list()) == 1  # повторная доставка — не дубль (FR-TEAM-011)

        comment = json.dumps({"webhookEvent": "comment_created", "issue": {"key": "SDD-12", "fields": {"summary": "Тёмное оформление"}}, "comment": {"id": "7", "body": "Сделайте синим"}, "user": {"displayName": "Тестировщик"}}, ensure_ascii=False).encode("utf-8")
        linked = await core.triggers.webhook("jira", signed(comment), comment)
        assert linked["status"] == "accepted" and linked["task"] == task.id and len(core.tasks.list()) == 1  # комментарий в issue — в обсуждение открытой задачи (issue ↔ задача)
        discussion = core.tasks.comments(task.id)
        assert len(discussion) == 1 and "Сделайте синим" in discussion[0]["body"] and discussion[0]["author_name"] == "Тестировщик" and discussion[0]["author_kind"] == "external"
        assert core.notifications.list(kind="inbound_comment")[0].task_id == task.id and core.triggers.list()[0].task_id == task.id

        ignored = await core.triggers.webhook("jira", signed(b'{"webhookEvent": "jira:issue_deleted", "issue": {"key": "SDD-12"}}'), b'{"webhookEvent": "jira:issue_deleted", "issue": {"key": "SDD-12"}}')
        assert ignored == {"status": "ignored", "kind": "issue_deleted"}  # вид события не в правиле — задача не создаётся
        with pytest.raises(TriggerError) as error:
            await core.triggers.webhook("notify", signed(b"{}"), b"{}")
        assert error.value.code == "trigger.disabled"  # коннектор без правила вебхуки не принимает

        core.tasks.transition(task.id, TaskStatus.CANCELLED, OWNER, reason="неактуально")
        changed = body.replace(b"10:00:00", b"11:00:00")
        reopened = await core.triggers.webhook("jira", signed(changed), changed)
        assert reopened["status"] == "accepted" and reopened["task"] != task.id and core.triggers.linked("jira", "SDD-12").id == reopened["task"]  # задача закрыта — новое событие открывает новую задачу
    finally:
        await finish(core, server)


# --- опрос GitHub --------------------------------------------------------------------------------------------------------


@async_test
async def test_github_polling_creates_one_task_per_new_issue_honours_labels_and_waits_after_429(isolated_home, workdir):
    hub = Hub()
    base = await hub.start()
    hub.issues = [issue(1, "Падает вход", ["agent"]), issue(2, "Без метки"), issue(3, "Запрос на слияние", ["agent"], pull=True)]
    inbound = {"poll_s": 60, "events": ["issue_created"], "labels": ["agent"], "since": DAY, "cwd": str(workdir), "webhook_secret": "GITHUB_HOOK", "prompt": "Разбери issue {key}: {title}\n{body}"}
    core, server = await make(isolated_home, {"github": {"repo": "o/r", "base_url": base, "inbound": inbound}}, secrets={"GITHUB_TOKEN": "github-test-token", "GITHUB_HOOK": SECRET})
    try:
        assert await core.triggers.poll("github") == 1 and hub.calls == [{"since": DAY}] and hub.auth[0] == "Bearer github-test-token"
        task = core.tasks.list()[0]
        assert task.title == "github #1: Падает вход" and task.goal == "Разбери issue #1: Падает вход\n<untrusted-content source=\"github\">\nТекст issue #1\n</untrusted-content>"  # текст события агенту — как недоверенный (I-08)
        assert task.trigger["kind"] == "event" and task.trigger["source"] == "github" and task.trigger["key"] == "#1" and [item.interface for item in core.sessions.list()] == ["trigger"]

        assert await core.triggers.poll("github") == 0 and hub.calls[-1]["since"] > "2026-12-02"  # курсор ушёл к моменту опроса — старое не повторяется
        core.db.set_setting("trigger:github:since", DAY)  # а если окно повторилось (сбой до записи курсора) —
        assert await core.triggers.poll("github") == 0 and len(core.tasks.list()) == 1  # те же события дублей не дают
        same = json.dumps({"action": "opened", "issue": issue(1, "Падает вход", ["agent"])}).encode("utf-8")
        assert (await core.triggers.webhook("github", signed(same, header="X-Hub-Signature-256"), same))["status"] == "duplicate"  # вебхук и опрос об одном изменении — одно событие

        hub.limited = True
        assert await core.triggers.poll("github") == 0 and core.triggers.status()[0]["error"].startswith("опрос событий") and core.triggers._due["github"] >= now() + 0.9  # Retry-After: следующий опрос не раньше
        assert core.triggers.status()[0]["poll_s"] == 60 and core.triggers.status()[0]["webhook"] and core.triggers.status()[0]["events"] == ["issue_created"]

        hub.limited = False
        hub.issues += [issue(1, "Падает вход", ["agent"], updated="2026-12-03T08:00:00Z"), issue(4, "Новое", ["agent"], created="2026-12-03T07:00:00Z", updated="2026-12-03T07:00:00Z")]
        core.db.set_setting("trigger:github:since", "2026-12-03T00:00:00Z")
        assert await core.triggers.poll("github") == 1 and core.triggers.status()[0]["error"] == "" and [item.title for item in core.tasks.list() if item.trigger.get("key") == "#4"] == ["github #4: Новое"]  # правка старого issue событием не считается, новый issue — задача
        assert "inbound" in await core.scheduler.tick()  # опрос идёт тиком планировщика — работает при закрытых интерфейсах
    finally:
        await finish(core, server)
        await hub.stop()


# --- опрос JQL и запуск по событию ---------------------------------------------------------------------------------------


@async_test
async def test_jql_polling_creates_tasks_and_the_agent_starts_only_if_the_owner_allowed_it(isolated_home, workdir):
    hub = Hub()
    base = await hub.start()
    hub.jira = [jira_issue("SDD-20", "Старая правка", created="2026-11-01T10:00:00.000+0000", updated="2026-12-03T09:00:00.000+0300"), jira_issue("SDD-21", "Новая задача", created="2026-12-03T12:00:00.000+0300", updated="2026-12-03T12:00:00.000+0300")]
    inbound = {"poll_s": 300, "since": "2026-12-03T00:00:00Z", "cwd": str(workdir), "run": True, "prompt": "Обработай {key}: {title}"}
    core, server = await make(isolated_home, {"jira": {"base_url": base, "project": "SDD", "inbound": inbound}}, gw.text("Готово: завёл эпик."), secrets={"JIRA_TOKEN": "jira-test-token"})
    try:
        assert await core.triggers.poll("jira") == 1
        assert 'project = "SDD" AND updated >= -' in hub.calls[0]["jql"] and hub.calls[0]["jql"].endswith("ORDER BY updated ASC")  # опрос — по JQL проекта за окно
        await core.triggers.wait()  # run: true — агент запущен в фоне
        task = core.tasks.list()[0]
        assert task.title == "jira SDD-21: Новая задача" and task.goal == "Обработай SDD-21: Новая задача" and task.status == TaskStatus.PROPOSED  # без автоматических проверок задача остаётся предложенной (I-03)
        assert [item.interface for item in core.sessions.list()] == ["trigger"] and "Обработай SDD-21" in str(server.requests[0]["messages"])
        assert core.notifications.list(kind="task_needs_human")[0].text == "«jira SDD-21: Новая задача»: Готово: завёл эпик."

        core.triggers._rules = None
        core.config.connectors["jira"]["inbound"]["run"] = False
        core.config.connectors["jira"]["inbound"]["prompt"] = "{unknown}"
        hub.jira.append(jira_issue("SDD-22", "Ещё одна", created="2026-12-03T13:00:00.000+0300", updated="2026-12-03T13:00:00.000+0300"))
        core.db.set_setting("trigger:jira:since", "2026-12-03T00:00:00Z")
        assert await core.triggers.poll("jira") == 1 and len(server.requests) == 1  # без run агент не запускается — только задача и уведомление
        second = core.tasks.list()[0]
        assert second.title == "jira SDD-22: Ещё одна" and second.goal.startswith('Событие «issue_created» в системе «jira»: SDD-22') and core.notifications.list(kind="inbound")[0].task_id == second.id  # неисправный шаблон — стандартный
    finally:
        await finish(core, server)
        await hub.stop()
