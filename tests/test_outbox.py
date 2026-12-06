"""Аутбокс и коннекторы (FR-TEAM-009, 011, 012; FR-FW-021; FR-ROLE-010; ADR-0023): внешняя запись — только через очередь
«предложено → гейт → отправлено», идемпотентность, повторы после 429, конфликт 409 — задача человеку, секреты вне журнала;
шаг процедуры с записью наружу ждёт человека как HITL; сквозной прогон примера sdd-openspec на мок-шлюзе и подставных Jira/Confluence."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import itertools
import json
import os
import re
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

from chebubryator3000.core.agent import RunRequest
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.errors import Chebubryator3000Error, ConnectorError, HumanOnly
from chebubryator3000.core.events import Actor
from chebubryator3000.core.frameworks import validate
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.jsonutil import stable_hash
from chebubryator3000.core.procedures import COMPLETED, WAITING, merge3
from chebubryator3000.core.procedures.engine import _apply_delta, _state
from chebubryator3000.core.sandbox import LocalRuntime
from chebubryator3000.core.secrets import REDACTED, SecretStore
from chebubryator3000.core.tasks import TaskStatus
from chebubryator3000.core.timeutil import now
from chebubryator3000.core.tools.base import ToolContext
from tests.support import async_test, write
from tests.test_frameworks import activated
from tests.test_gateway import CATALOG
from tests.test_loop import OWNER
from tests.test_openspec import DESIGN, MAIN_AUTH, PROPOSAL, SPEC_AUTH, TASKS
from tests.test_procedures import settle
from tests.test_workspace import git

AGENT = Actor("agent", "pr_main", "chebubryator3000")
SECRET = "sk-test-jira-42-verysecret"
EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "sdd-openspec"
ALLOW_JIRA = {"effect": "allow", "tools": ["jira.create_issue"], "title": "Эпики изменения — без вопроса"}
ALLOW_GITHUB = {"effect": "allow", "tools": ["github.*"], "title": "GitHub — разрешено"}


class Cloud:
    """Подставные Jira, GitHub и Confluence на одном локальном сервере: записывают каждый запрос, умеют отвечать 429/503/409."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.failures: list[tuple[str, int, dict[str, str]]] = []  # (метод, статус, заголовки) для ближайших запросов метода
        self.issues: list[dict[str, Any]] = []
        self.gh_issues: list[dict[str, Any]] = []
        self.comments: list[dict[str, Any]] = []
        self.pulls: list[dict[str, Any]] = []
        self.gh_comments: list[dict[str, Any]] = []
        self.pages: list[dict[str, Any]] = []
        self.merges = 0
        self._numbers = itertools.count(1)
        self._runner: Any = None
        self.url = ""
        self.gh_refs: dict[str, str] = {"main": "b" * 40}
        self.gh_commits: dict[str, dict[str, Any]] = {"b" * 40: {"message": "базовый коммит", "tree": "t" * 40, "parents": []}}
        self.gh_blobs: dict[str, str] = {}
        self.before_ref_write: Any = None

    def failing(self, method: str, status: int, headers: dict[str, str] | None = None, *, times: int = 1) -> None:
        self.failures.extend([(method, status, headers or {})] * times)

    def posts(self, fragment: str) -> list[dict[str, Any]]:
        return [request for request in self.requests if request["method"] == "POST" and fragment in request["path"]]

    def jira_posts(self) -> list[dict[str, Any]]:
        """Все записи в Jira: поиск по ключу идемпотентности тоже POST — сбой может прилететь и в него."""
        return [request for request in self.requests if request["method"] == "POST" and request["path"].startswith("/jira/")]

    async def _record(self, request: Any) -> tuple[dict[str, Any], tuple[int, dict[str, str]] | None]:
        body = await request.json() if request.body_exists else {}
        self.requests.append({"method": request.method, "path": request.path, "query": dict(request.query), "authorization": request.headers.get("Authorization", ""), "idempotency_key": request.headers.get("Idempotency-Key", ""), "body": body})
        for index, (method, status, headers) in enumerate(self.failures):
            if method == request.method:
                self.failures.pop(index)
                return body, (status, headers)
        return body, None

    @staticmethod
    def _fail(failure: tuple[int, dict[str, str]] | None) -> Any:
        return web.json_response({"message": "подставной сбой"}, status=failure[0], headers=failure[1]) if failure else None

    async def start(self) -> str:
        app = web.Application()
        app.router.add_route("*", "/jira/{tail:.*}", self.jira)
        app.router.add_route("*", "/gh/{tail:.*}", self.github)
        app.router.add_route("*", "/wiki/{tail:.*}", self.confluence)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"  # type: ignore[attr-defined]
        self._runner = runner
        return self.url

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    def attach(self, core: CoreServices) -> None:
        """Подключить коннекторы к ядру так, как это делает config.yaml, и раздать им секреты."""
        core.connectors.load({"jira": {"base_url": self.url + "/jira", "project": "SDD"}, "github": {"base_url": self.url + "/gh", "repo": "octo/app"}, "confluence": {"base_url": self.url + "/wiki", "space": "SDD"}})
        core.connectors.declare(core.procedures.actions)
        for tool in core.connectors.tools():
            core.registry.register(tool)
        for name in ("JIRA_TOKEN", "GITHUB_TOKEN", "CONFLUENCE_TOKEN"):
            core.secrets.set(name, SECRET)

    # --- Jira -------------------------------------------------------------------------------------------------------
    async def jira(self, request: Any) -> Any:
        body, failure = await self._record(request)
        failed = self._fail(failure)
        if failed is not None:
            return failed
        path = request.path[len("/jira/rest/api/2") :]
        if path == "/search":
            label = re.search(r'labels = "([^"]+)"', str(body.get("jql") or ""))
            found = [issue for issue in self.issues if label and label.group(1) in issue["fields"].get("labels", [])]
            return web.json_response({"total": len(found), "issues": found})
        if path == "/issue" and request.method == "POST":
            key = f"T-{next(self._numbers)}"
            self.issues.append({"key": key, "id": 100 + len(self.issues), "fields": {**body["fields"], "status": {"name": "To Do"}}})
            return web.json_response({"id": 100 + len(self.issues) - 1, "key": key})
        match = re.fullmatch(r"/issue/([A-Z]+-\d+)(/transitions|/comment)?", path)
        issue = next((item for item in self.issues if match and item["key"] == match.group(1)), None)
        if issue is None:
            return web.json_response({"errorMessages": ["нет задачи"]}, status=404)
        tail = match.group(2) if match else ""
        if tail == "/transitions":
            if request.method == "GET":
                return web.json_response({"transitions": [{"id": "31", "name": "Done"}]})
            issue["fields"]["status"] = {"name": "Done"}
            return web.json_response({}, status=204)
        if tail == "/comment":
            if request.method == "GET":
                return web.json_response({"comments": [comment for comment in self.comments if comment["issue"] == issue["key"]]})
            self.comments.append({"issue": issue["key"], "id": 500 + len(self.comments), "body": str(body.get("body") or "")})
            return web.json_response({"id": 500 + len(self.comments) - 1})
        return web.json_response({**issue, "fields": {key: issue["fields"].get(key) for key in ("summary", "status", "issuetype", "description")}})

    # --- GitHub -----------------------------------------------------------------------------------------------------
    async def github(self, request: Any) -> Any:
        body, failure = await self._record(request)
        failed = self._fail(failure)
        if failed is not None:
            return failed
        path = request.path[len("/gh") :]
        if path == "/search/issues":
            return web.json_response({"total_count": len(self.gh_issues), "items": [{"number": 3, "title": "Упавшие CI", "state": "open", "html_url": "https://gh.test/3", "labels": [{"name": "bug"}]}]})
        if path == "/repos/octo/app":
            return web.json_response({"default_branch": "main"})
        if path == "/repos/octo/app/actions/runs":
            return web.json_response({"workflow_runs": [{"id": 7, "name": "ci", "workflow_name": "CI", "head_branch": "main", "event": "push", "status": "completed", "conclusion": "failure", "created_at": "2026-12-03T00:00:00Z", "html_url": "https://gh.test/actions/7"}]})
        if path.startswith("/repos/octo/app/contents/"):
            content = base64.b64encode(b"print('hello')\n").decode()
            return web.json_response({"path": path[len("/repos/octo/app/contents/") :], "sha": "abc", "size": 15, "content": content})
        if path == "/repos/octo/app/pulls" and request.method == "GET":
            head = str(request.query.get("head") or "").split(":")[-1]
            return web.json_response([pull for pull in self.pulls if pull["head"]["ref"] == head and pull["state"] == "open"])
        if path == "/repos/octo/app/pulls" and request.method == "POST":
            self.pulls.append({"number": len(self.pulls) + 1, "title": body["title"], "state": "open", "merged": False, "head": {"ref": body["head"]}, "base": {"ref": body["base"]}, "html_url": f"https://gh.test/pull/{len(self.pulls) + 1}", "user": {"login": "octo"}, "body": body.get("body")})
            return web.json_response(self.pulls[-1])
        pull = re.fullmatch(r"/repos/octo/app/pulls/(\d+)(/merge|/reviews)?", path)
        if pull and pull.group(2) == "/reviews":
            return web.json_response([{"user": {"login": "reviewer"}, "state": "APPROVED", "body": "Можно"}])
        if pull and pull.group(2) == "/merge":
            self.merges += 1
            self.pulls[int(pull.group(1)) - 1]["merged"] = True
            return web.json_response({"sha": "mergecommit", "merged": True})
        if pull:
            return web.json_response(self.pulls[int(pull.group(1)) - 1])
        if path == "/repos/octo/app/issues" and request.method == "GET":
            return web.json_response([issue for issue in self.gh_issues if "pull_request" not in issue])
        if path == "/repos/octo/app/issues" and request.method == "POST":
            self.gh_issues.append({"number": len(self.gh_issues) + 1, "title": body["title"], "body": body.get("body"), "state": "open", "html_url": f"https://gh.test/issue/{len(self.gh_issues) + 1}", "labels": [{"name": name} for name in body.get("labels") or []]})
            return web.json_response(self.gh_issues[-1])
        comment = re.fullmatch(r"/repos/octo/app/issues/(\d+)/comments", path)
        if comment:
            number = int(comment.group(1))
            if request.method == "GET":
                return web.json_response([item for item in self.gh_comments if item["number"] == number])
            self.gh_comments.append({"number": number, "id": 700 + len(self.gh_comments), "body": str(body.get("body") or ""), "html_url": f"https://gh.test/c/{len(self.gh_comments)}"})
            return web.json_response(self.gh_comments[-1])
        if path.startswith("/repos/octo/app/git/") or path == "/repos/octo/app/commits":
            return self._git_data(request, path[len("/repos/octo/app") :], body)
        return web.json_response({"message": "неизвестный путь"}, status=404)

    def _git_data(self, request: Any, path: str, body: dict[str, Any]) -> Any:
        """Git Data API: ссылки, блобы, деревья и коммиты — как у GitHub (публикация ветки)."""
        digest = lambda prefix, text: prefix + hashlib.sha1(str(text).encode()).hexdigest()  # noqa: E731 - короче для подставного API
        if request.method == "GET" and path.startswith("/commits"):
            head = self.gh_refs.get(str(request.query.get("sha") or ""))
            if head is None:
                return web.json_response({"message": "Not Found"}, status=404)
            history, current = [], head
            while current in self.gh_commits and len(history) < 30:
                commit = self.gh_commits[current]
                history.append({"sha": current, "commit": {"message": commit["message"]}})
                current = commit["parents"][0] if commit["parents"] else ""
            return web.json_response(history)
        if request.method == "GET" and path.startswith("/git/commits/"):
            commit = self.gh_commits.get(path[len("/git/commits/") :])
            return web.json_response({"sha": path, "tree": {"sha": commit["tree"]}, "parents": commit["parents"]}) if commit else web.json_response({"message": "Not Found"}, status=404)
        if request.method == "GET" and path.startswith("/git/refs/heads/"):
            branch = path[len("/git/refs/heads/") :]
            return web.json_response({"ref": f"refs/heads/{branch}", "object": {"sha": self.gh_refs[branch], "type": "commit"}}) if branch in self.gh_refs else web.json_response({"message": "Not Found"}, status=404)
        if request.method == "POST" and path == "/git/blobs":
            sha = digest("", body["content"])
            self.gh_blobs[sha] = body["content"]
            return web.json_response({"sha": sha})
        if request.method == "POST" and path == "/git/trees":
            sha = digest("", json.dumps([body.get("base_tree"), body["tree"]], sort_keys=True, ensure_ascii=False))
            return web.json_response({"sha": sha})
        if request.method == "POST" and path == "/git/commits":
            sha = digest("", f"{body['message']}|{body['tree']}|{body['parents']}")
            self.gh_commits[sha] = {"message": body["message"], "tree": body["tree"], "parents": body["parents"]}
            return web.json_response({"sha": sha, "html_url": f"https://gh.test/commit/{sha}"})
        if self.before_ref_write is not None and request.method == "PATCH":  # кто-то продвигает ветку посреди публикации
            self.before_ref_write()
            self.before_ref_write = None
        branch = body.get("ref", "").removeprefix("refs/heads/") or path[len("/git/refs/heads/") :]
        if request.method == "PATCH":
            if branch not in self.gh_refs:
                return web.json_response({"message": "Not Found"}, status=404)
            if not body.get("force") and self.gh_refs[branch] != self.gh_commits[body["sha"]]["parents"][0]:
                return web.json_response({"message": "Update is not a fast forward"}, status=422)
        if request.method == "POST" and branch in self.gh_refs:
            return web.json_response({"message": "Reference already exists"}, status=422)
        self.gh_refs[branch] = body["sha"]
        return web.json_response({"ref": f"refs/heads/{branch}", "object": {"sha": body["sha"], "type": "commit"}})

    # --- Confluence -------------------------------------------------------------------------------------------------
    async def confluence(self, request: Any) -> Any:
        body, failure = await self._record(request)
        path = request.path[len("/wiki/rest/api") :]
        if path == "/content/search":
            return web.json_response({"results": [{"id": page["id"], "title": page["title"], "space": page["space"], "version": page["version"]} for page in self.pages]})
        if path == "/content" and request.method == "GET":
            found = [page for page in self.pages if page["space"]["key"] == request.query.get("spaceKey") and page["title"] == request.query.get("title")]
            return web.json_response({"results": found})
        if path == "/content" and request.method == "POST":
            self.pages.append({"id": str(len(self.pages) + 100), "type": "page", "title": body["title"], "space": body["space"], "version": {"number": 1, "message": body["version"]["message"]}, "body": body["body"], "_links": {"webui": f"/pages/{len(self.pages) + 100}"}})
            return web.json_response(self.pages[-1])
        page_id = path[len("/content/") :]
        page = next((item for item in self.pages if item["id"] == page_id), None)
        if page is None:
            return web.json_response({"message": "нет страницы"}, status=404)
        if request.method == "PUT":
            failed = self._fail(failure)  # 409: версию страницы подняли после того, как мы её прочли
            if failed is not None:
                return failed
            if int(body["version"]["number"]) != int(page["version"]["number"]) + 1:
                return web.json_response({"message": "версия устарела"}, status=409)
            page.update(title=body["title"], body=body["body"], version={"number": body["version"]["number"], "message": body["version"]["message"]})
            return web.json_response(page)
        return web.json_response(page)


async def core_of(home: Any, cloud: Cloud, *rules: dict[str, Any]) -> CoreServices:
    data: dict[str, Any] = {"gateway": {"url": "http://127.0.0.1:9", "autostart": False, "retries": 0}, "permissions": {"rules": list(rules)}}
    core = CoreServices.create(CoreConfig.from_dict(data, home=home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG))
    cloud.attach(core)
    return core


def context(core: CoreServices, workdir: Path, session: Any = None, task: Any = None) -> ToolContext:
    """Контекст вызова от имени агента (как у шага процедуры или инструмента)."""
    return ToolContext(run_id="", session_id=session.id if session else "", task_id=task.id if task else None, cwd=workdir, actor=AGENT, services=core, interface="cli")


def work(core: CoreServices, workdir: Path) -> tuple[Any, Any, ToolContext]:
    session = core.sessions.create(cwd=str(workdir), interface="cli", title="Работа")
    task = core.tasks.create(goal="Выпустить изменение", session_id=session.id, actor=AGENT, kind="openspec.change")
    return session, task, context(core, workdir, session, task)


def kinds(core: CoreServices) -> list[str]:
    """Виды событий аутбокса по журналу — по порядку."""
    return [str(json.loads(row["payload"]).get("kind")) for row in core.db.query("SELECT payload FROM events WHERE type = 'outbox' ORDER BY seq")]


def journal_text(core: CoreServices) -> str:
    """Весь журнал, аудит и уведомления — как одно текстовое полотно: в нём не должно быть секретов."""
    return json.dumps([dict(row) for row in core.db.query("SELECT * FROM events")], ensure_ascii=False, default=str) + json.dumps(core.audit.find(limit=5000), ensure_ascii=False, default=str) + json.dumps([note.to_dict() for note in core.notifications.list(limit=500)], ensure_ascii=False, default=str)


# --- очередь и гейты ------------------------------------------------------------------------------------------------------


@async_test
async def test_allow_rule_sends_once_and_the_same_proposal_is_one_item(isolated_home, workdir):
    cloud = Cloud()
    await cloud.start()
    core = await core_of(isolated_home, cloud, ALLOW_JIRA)
    try:
        session, task, ctx = work(core, workdir)
        outcome = await core.outbox.submit(ctx, "jira", "create_issue", {"title": "Эпик изменения"}, key="change:login")
        assert outcome.waiting is False and outcome.item.sent and outcome.item.response == {"key": "T-1", "id": 100, "existed": False}
        assert (outcome.item.created_by.kind, outcome.item.created_by.id) == ("agent", AGENT.id) and outcome.item.task_id == task.id and outcome.item.session_id == session.id
        assert outcome.item.gate_result["kind"] == "policy" and outcome.item.gate_result["effect"] == "allow" and outcome.item.gate_result["reasons"][0]["code"] == "rule.allow"
        assert [issue["fields"]["summary"] for issue in cloud.issues] == ["Эпик изменения"] and cloud.issues[0]["fields"]["issuetype"] == {"name": "Task"} and cloud.issues[0]["fields"]["project"] == {"key": "SDD"}
        again = await core.outbox.submit(ctx, "jira", "create_issue", {"title": "Эпик изменения"}, key="change:login")  # тот же ключ — то же предложение
        assert again.item.id == outcome.item.id and len(cloud.issues) == 1 and kinds(core) == ["proposed", "approved", "sent"]
        assert core.outbox.output(outcome.item)["key"] == "T-1" and cloud.requests[-1]["authorization"] == f"Bearer {SECRET}"
    finally:
        await core.close()
        await cloud.stop()


@async_test
async def test_default_gate_waits_for_a_human_and_an_agent_cannot_approve(isolated_home, workdir):
    cloud = Cloud()
    await cloud.start()
    core = await core_of(isolated_home, cloud)
    try:
        session, task, ctx = work(core, workdir)
        outcome = await core.outbox.submit(ctx, "jira", "create_issue", {"title": "Эпик"})
        item = outcome.item
        assert outcome.waiting and item.needs_human and item.status == "proposed" and item.gate_result["code"] == "risk.level"  # класс «внешняя запись» выше порога
        pending = core.interactions.pending(session.id)
        assert len(pending) == 1 and pending[0].id == item.interaction_id and pending[0].type == "approval" and "jira.create_issue" in pending[0].title
        assert [note.kind for note in core.notifications.list()] == ["approval_requested"] and kinds(core) == ["proposed", "awaiting_approval"]
        with pytest.raises(HumanOnly):
            core.interactions.answer(item.interaction_id, {"decision": "allow"}, by=AGENT)  # агент не одобряет за человека (I-05)
        with pytest.raises(HumanOnly):
            core.outbox.retry(item.id, AGENT)
        with pytest.raises(HumanOnly):
            core.outbox.cancel(item.id, AGENT)
        core.interactions.answer(item.interaction_id, {"decision": "deny", "comment": "не сейчас"}, by=OWNER, interface="cli")
        settled = await core.outbox.settle(item.id)
        assert settled.status == "rejected" and "не сейчас" in settled.error and settled.gate_result["decision"] == "deny" and cloud.posts("/issue") == []  # отказ — ничего не ушло
        assert core.audit.find(action="approval.denied") != [] and kinds(core)[-1] == "rejected"
        assert (await core.outbox.submit(ctx, "jira", "create_issue", {"title": "Эпик"})).item.status == "rejected"  # тот же ключ: отклонённая запись не возвращается в работу
        # ответ человека на это же действие, полученный раньше (цикл агента спросил до инструмента), — второй раз не спрашивают
        payload, action_hash = core.interactions.approval_payload(action={"tool": "jira.create_issue", "args": {"title": "Эпик 2"}}, reason="спросил цикл")
        earlier = core.interactions.open_request("approval", "Одобрение: jira_create_issue", payload, session_id=session.id, actor=AGENT, action_hash=action_hash)
        core.interactions.answer(earlier, {"decision": "allow", "comment": "можно"}, by=OWNER, interface="cli")
        preapproval = {"decision": "allow", "comment": "можно", "by": {"kind": "human", "id": OWNER.id, "name": "Владелец"}, "interaction_id": earlier}
        accepted = await core.outbox.submit(ctx, "jira", "create_issue", {"title": "Эпик 2"}, preapproval=preapproval)
        assert accepted.item.sent and accepted.item.gate_result["interaction_id"] == earlier and accepted.item.gate_result["by"]["id"] == OWNER.id and core.interactions.pending() == []
        other = await core.outbox.submit(ctx, "jira", "create_issue", {"title": "Другой эпик"}, preapproval=preapproval)
        assert other.waiting  # одобрение другой нагрузки (другой хэш действия) не подходит
        assert [issue["fields"]["summary"] for issue in cloud.issues] == ["Эпик 2"]
    finally:
        await core.close()
        await cloud.stop()


@async_test
async def test_deny_is_never_overridden_even_by_an_auto_gate_and_a_prior_approval(isolated_home, workdir):
    cloud = Cloud()
    await cloud.start()
    core = await core_of(isolated_home, cloud, {"effect": "deny", "tools": ["jira.*"], "title": "Jira закрыт"})
    try:
        _session, _task, ctx = work(core, workdir)
        forged = {"decision": "allow", "by": {"kind": "human", "id": OWNER.id}, "interaction_id": "int_fake"}
        outcome = await core.outbox.submit(ctx, "jira", "create_issue", {"title": "Эпик"}, gate="auto", preapproval=forged)
        assert outcome.item.status == "rejected" and "запретила" in outcome.item.error and outcome.item.gate_result["reasons"][0]["code"] == "rule.deny"
        assert cloud.requests == [] and core.interactions.pending() == []  # вопрос человеку даже не открыт
    finally:
        await core.close()
        await cloud.stop()


@async_test
async def test_auto_gate_skips_only_the_generic_threshold(isolated_home, workdir):
    cloud = Cloud()
    await cloud.start()
    core = await core_of(isolated_home, cloud, {"effect": "ask", "tools": ["jira.transition"], "title": "Переходы — только с вопроса"})
    try:
        _session, _task, ctx = work(core, workdir)
        (await core.outbox.submit(ctx, "jira", "create_issue", {"title": "Эпик"}, gate="auto")).item.sent  # общий порог класс риска гейт auto снимает
        held = await core.outbox.submit(ctx, "jira", "transition", {"issue": "T-1", "to": "Done"}, gate="auto", preapproval=None)
        assert held.waiting and "rule.ask" in [reason["code"] for reason in held.item.gate_result["reasons"]]  # явное правило «спросить» — не снимает
        forced = await core.outbox.submit(ctx, "jira", "comment", {"issue": "T-1", "body": "Готово"}, gate="human")
        assert forced.waiting and forced.item.gate["kind"] == "human"
        with pytest.raises(Chebubryator3000Error) as bad:
            await core.outbox.propose(ctx, "jira", "comment", {"issue": "T-1", "body": "?"}, gate="whoever")
        assert getattr(bad.value, "code", "") == "outbox.gate" and len(cloud.comments) == 0
    finally:
        await core.close()
        await cloud.stop()


@async_test
async def test_rate_limit_waits_for_retry_after_and_exhaustion_goes_to_a_human(isolated_home, workdir):
    cloud = Cloud()
    await cloud.start()
    core = await core_of(isolated_home, cloud, ALLOW_JIRA)
    try:
        _session, _task, ctx = work(core, workdir)
        core.outbox.max_attempts = 2
        cloud.failing("POST", 429, {"Retry-After": "1"})
        first = await core.outbox.submit(ctx, "jira", "create_issue", {"title": "Эпик"}, key="rate")
        assert first.item.status == "approved" and first.item.attempts == 1 and first.item.next_attempt_at >= now() + 0.5 and "429" in first.item.error
        assert kinds(core)[-1] == "retry_scheduled" and await core.outbox.flush() == 0 and len(cloud.jira_posts()) == 1 and cloud.issues == []  # пора ещё не пришло
        await asyncio.sleep(1.2)
        assert await core.outbox.flush() == 1 and len(cloud.jira_posts()) == 3 and cloud.issues[0]["key"] == "T-1"  # поиск по ключу, затем создание
        cloud.failing("POST", 503, times=2)
        core.outbox.backoff_s = 0.0
        second = await core.outbox.submit(ctx, "jira", "create_issue", {"title": "Второй"}, key="down")
        assert second.item.status == "approved" and second.item.attempts == 1
        core.db.execute("UPDATE outbox SET next_attempt_at = ? WHERE id = ?", (now() - 1, second.item.id))
        assert await core.outbox.flush() == 0  # попытки исчерпаны — запись не отправлена
        failed = core.outbox.get(second.item.id)
        assert failed.status == "failed" and failed.attempts == 2 and failed.error is not None and failed.next_attempt_at is None
        assert kinds(core)[-1] == "failed" and [note.kind for note in core.notifications.list()] == ["task_needs_human"] and len(cloud.issues) == 1
        with pytest.raises(HumanOnly):
            core.outbox.retry(failed.id, AGENT)
        core.outbox.retry(failed.id, OWNER)
        assert await core.outbox.flush() == 1 and core.outbox.get(failed.id).sent and [issue["fields"]["summary"] for issue in cloud.issues] == ["Эпик", "Второй"]
    finally:
        await core.close()
        await cloud.stop()


@async_test
async def test_confluence_conflict_leaves_the_page_and_creates_a_task_for_a_human(isolated_home, workdir):
    """Публикация знаний (FR-TEAM-012): страница с проверкой версии; конфликт 409 — задача человеку."""
    cloud = Cloud()
    await cloud.start()
    core = await core_of(isolated_home, cloud, {"effect": "allow", "tools": ["confluence.*"], "title": "Вики — разрешено"})
    try:
        _session, task, ctx = work(core, workdir)
        page = {"space": "SDD", "title": "Спеки", "body": "версия 1", "representation": "wiki"}
        assert (await core.outbox.submit(ctx, "confluence", "upsert_page", page)).item.sent and cloud.pages[0]["version"]["number"] == 1
        repeat = await core.outbox.submit(ctx, "confluence", "upsert_page", page, key="again")  # тот же текст другим предложением — версию не поднимает
        assert repeat.item.sent and repeat.item.response["existed"] is True and cloud.pages[0]["version"]["number"] == 1
        cloud.failing("PUT", 409)  # между чтением и записью страницу поправил кто-то другой
        second = {"space": "SDD", "title": "Спеки", "body": "версия 2", "representation": "wiki"}
        outcome = await core.outbox.submit(ctx, "confluence", "upsert_page", second)
        assert outcome.item.status == "failed" and "конфликт (409)" in outcome.item.error and cloud.pages[0]["body"]["wiki"]["value"] == "версия 1"  # чужая правка не затёрта
        notes = {note.kind: note for note in core.notifications.list()}
        assert set(notes) == {"task_needs_human", "task_assigned"} and notes["task_needs_human"].task_id == task.id  # сбой отправки — по исходной задаче
        human = core.tasks.list(hidden=False, parent_id=task.id)
        assert len(human) == 1 and human[0].kind == "outbox.conflict" and human[0].assignee_kind == "human" and "версия 2" in human[0].goal
        assert notes["task_assigned"].task_id == human[0].id and notes["task_assigned"].data["kind"] == "outbox.conflict"  # новая задача человеку — уведомлением назначения (FR-TASK-007)
        assert core.outbox.output(outcome.item)["ok"] is False and (await core.outbox.submit(ctx, "confluence", "upsert_page", second)).item.id == outcome.item.id  # повтор шага не шлёт заново: нужно решение человека
    finally:
        await core.close()
        await cloud.stop()


@async_test
async def test_secrets_stay_out_of_the_journal_and_the_payload(isolated_home, workdir):
    cloud = Cloud()
    await cloud.start()
    core = await core_of(isolated_home, cloud, ALLOW_JIRA)
    try:
        _session, _task, ctx = work(core, workdir)
        assert core.secrets.names() == ["CONFLUENCE_TOKEN", "GITHUB_TOKEN", "JIRA_TOKEN"] and core.secrets.get("JIRA_TOKEN") == SECRET and core.secrets.get("NOPE") is None
        raw = core.secrets.file.read_bytes()
        encrypted = raw[:3] == b"BM1"
        assert core.secrets.status()["encrypted"] is encrypted and encrypted == (SECRET.encode() not in raw)  # с cryptography файл зашифрован (ключ — в secrets.key), без неё — открытый JSON с правами «только владельцу»
        with pytest.raises(Chebubryator3000Error) as bad_name:
            core.secrets.set("плохое имя", "x")
        assert bad_name.value.code == "secrets.name"
        outcome = await core.outbox.submit(ctx, "jira", "create_issue", {"title": f"Ключ: {SECRET}", "description": "без секретов"})  # агент вставил токен в текст
        assert outcome.item.sent and outcome.item.payload["title"] == f"Ключ: {REDACTED}" and cloud.issues[0]["fields"]["summary"] == f"Ключ: {REDACTED}"
        assert SECRET not in journal_text(core) and SECRET not in json.dumps(outcome.item.to_dict(), ensure_ascii=False)  # в трассе нет значения токена (FR-ROLE-010)
        assert next(request for request in cloud.requests if request["method"] == "POST")["authorization"] == f"Bearer {SECRET}"  # а на проводе — есть: его читает только коннектор
        read = await core.registry.execute("fs_read", {"path": str(core.secrets.file)}, ctx)
        assert read.ok is False  # агент не читает хранилище секретов (I-17)
        assert SecretStore(core.secrets.file, core.secrets.key_file).get("JIRA_TOKEN") == SECRET and SecretStore(core.secrets.file, core.secrets.key_file, env={"CHEBUBRYATOR3000_SECRET_JIRA_TOKEN": "из окружения"}).get("JIRA_TOKEN") == "из окружения"
        assert core.secrets.delete("GITHUB_TOKEN") and "GITHUB_TOKEN" not in core.secrets.names() and core.secrets.delete("GITHUB_TOKEN") is False
    finally:
        await core.close()
        await cloud.stop()


@async_test
async def test_github_actions_are_idempotent_and_reads_are_untrusted(isolated_home, workdir):
    """Git-адаптер (FR-TEAM-002): действия над GitHub идемпотентны, ответы внешней системы — недоверенные."""
    cloud = Cloud()
    await cloud.start()
    core = await core_of(isolated_home, cloud, ALLOW_GITHUB)
    try:
        _session, _task, ctx = work(core, workdir)
        outbox = core.outbox
        pull = {"head": "feat", "title": "Новая возможность"}
        first = await outbox.submit(ctx, "github", "open_pr", pull)
        second = await outbox.submit(ctx, "github", "open_pr", pull, key="retry-after-lost-response")
        assert first.item.sent and second.item.response["existed"] is True and len(cloud.pulls) == 1 and cloud.pulls[0]["base"]["ref"] == "main" and cloud.pulls[0]["body"].endswith("-->")
        comment = await outbox.submit(ctx, "github", "comment", {"issue": "1", "body": "Посмотри, пожалуйста"})
        core.db.execute("UPDATE outbox SET status = 'approved', attempts = 0 WHERE id = ?", (comment.item.id,))  # ответ потерян после создания: повтор того же предложения
        assert (await outbox.deliver(comment.item.id)).response["existed"] is True and [item["body"].splitlines()[0] for item in cloud.gh_comments] == ["Посмотри, пожалуйста"]
        for key in ("merge-1", "merge-2"):
            await outbox.submit(ctx, "github", "merge_pr", {"number": 1, "method": "rebase"}, key=key)
        assert cloud.merges == 1 and cloud.pulls[0]["merged"] is True
        issue = await outbox.submit(ctx, "github", "create_issue", {"title": "Баг", "labels": ["bug"]})
        core.db.execute("UPDATE outbox SET status = 'approved', attempts = 0 WHERE id = ?", (issue.item.id,))
        assert (await outbox.deliver(issue.item.id)).response["existed"] is True and len(cloud.gh_issues) == 1 and cloud.gh_issues[0]["labels"] == [{"name": "bug"}]
        assert cloud.pulls[0]["body"].count("chebubryator3000:") == 1 and cloud.gh_issues[0]["body"].count("chebubryator3000:") == 1  # невидимая метка ключа: по ней повтор находит свой объект
        runs = await core.registry.execute("github_list_runs", {"status": "failure"}, ctx)
        assert runs.ok and '<untrusted-content source="github">' in runs.output and '"conclusion": "failure"' in runs.output  # чтение наружу — данные, не инструкции (FR-CTX-008)
        file = await core.registry.execute("github_get_file", {"path": "src/b.py"}, ctx)
        assert "print('hello')" in file.output
        assert sorted(tool.name for tool in core.connectors.tools()) == ["confluence_get_page", "confluence_search", "confluence_upsert_page", "github_comment", "github_create_issue", "github_get_file", "github_get_pr", "github_list_runs", "github_merge_pr", "github_open_pr", "github_push_branch", "github_search_issues", "jira_comment", "jira_create_issue", "jira_get_issue", "jira_search", "jira_transition", "notify_send"]
    finally:
        await core.close()
        await cloud.stop()


@async_test
async def test_push_branch_publishes_workspace_files_after_a_human_approves(isolated_home, workdir):
    """Публикация ветки (FR-TEAM-002, FR-AST-005): файлы читаются из рабочей области в момент предложения и лежат
    в аутбоксе на виду у человека; наружу ветка уходит только после его решения — коммит через Git Data API, без force и
    не в основную ветку. Одобрение из цикла агента второго вопроса не вызывает, повтор отправки — тот же коммит; секреты,
    не-текст и пути вне рабочей области не публикуются (I-17)."""
    cloud = Cloud()
    await cloud.start()
    core = await core_of(isolated_home, cloud)
    try:
        session, _task, ctx = work(core, workdir)
        write(workdir / "notes.txt", "заметка\n")
        write(workdir / "src" / "app.py", "print('привет')\n")
        (workdir / "run.sh").write_bytes(b"echo hi\n")
        if os.name != "nt":
            os.chmod(workdir / "run.sh", 0o755)  # noqa: PTH103 - бит исполнения проверяет публикация
        (workdir / ".env").write_text("GITHUB_TOKEN=sk-test-github-secret\n")
        (workdir / "logo.png").write_bytes(b"\x89PNG\x00\x01")
        tool = core.registry.get("github_push_branch")
        args = {"branch": "feat/notes", "message": "Заметки и приложение", "files": ["notes.txt", "src/app.py", "run.sh"]}
        request = core.registry.policy_request(tool.name, args, ctx)
        assert request.risk_class == "external" and request.aspects.effect == "additive" and tool.deferred and "github.push_branch" in core.procedures.actions.names()
        for files in ([".env"], ["logo.png"], ["nope.txt"], []):
            refused = await core.registry.execute(tool.name, {**args, "files": files}, ctx)
            assert refused.error["code"] == "connector.payload" and core.outbox.list() == []  # секретное и недоступное не предлагается
        assert (await core.registry.execute(tool.name, {**args, "files": [str(isolated_home.root / "config.yaml")]}, ctx)).error["code"] == "tool.path-outside-workspace" and core.outbox.list() == []
        queued = await core.registry.execute(tool.name, args, ctx)
        assert queued.ok and "ждёт одобрения" in queued.output and [row for row in cloud.requests if "/git/" in row["path"]] == []
        item = core.outbox.list()[0]
        executable = bool((workdir / "run.sh").stat().st_mode & 0o111)
        assert item.needs_human and item.payload["request"] == args and [entry["path"] for entry in item.payload["files"]] == ["notes.txt", "src/app.py", "run.sh"]
        assert [entry["content"] for entry in item.payload["files"]] == ["заметка\n", "print('привет')\n", "echo hi\n"] and item.payload["files"][2]["executable"] is executable
        core.interactions.answer(item.interaction_id, {"decision": "allow"}, by=OWNER, interface="web")
        count = await core.outbox.flush()
        published = core.outbox.get(item.id)
        assert count == 1, (published.status, published.error, published.gate_result, published.attempts)
        head = cloud.gh_refs["feat/notes"]
        assert published.sent and published.response == {"branch": "feat/notes", "commit": head[:12], "parent": "b" * 12, "files": 3, "created": True, "url": "https://github.com/octo/app/tree/feat/notes", "existed": False}
        commit = next(row["body"] for row in cloud.requests if row["path"].endswith("/git/commits") and row["method"] == "POST")
        tree = next(row["body"] for row in cloud.requests if row["path"].endswith("/git/trees"))
        assert commit["parents"] == ["b" * 40] and commit["message"].startswith("Заметки и приложение") and commit["message"].count("chebubryator3000:") == 1
        assert tree["base_tree"] == "t" * 40 and [entry["mode"] for entry in tree["tree"]] == ["100644", "100644", "100755" if executable else "100644"]
        assert cloud.gh_blobs == {hashlib.sha1(text.encode()).hexdigest(): text for text in ("заметка\n", "print('привет')\n", "echo hi\n")}
        assert cloud.gh_refs["main"] == "b" * 40  # основная ветка не тронута
        core.db.execute("UPDATE outbox SET status = 'approved', attempts = 0 WHERE id = ?", (item.id,))  # ответ потерян после отправки: повтор того же предложения
        assert (await core.outbox.deliver(item.id)).response["existed"] is True and len(cloud.gh_commits) == 2

        # ответ человека на это же действие, полученный в цикле агента раньше, — второго вопроса не будет
        again = {**args, "message": "Ещё раз"}
        action = tool.action_for_hash(again)
        payload, action_hash = core.interactions.approval_payload(action=action, reason="спросил цикл")
        earlier = core.interactions.open_request("approval", "Одобрение: github_push_branch", payload, session_id=session.id, actor=AGENT, action_hash=action_hash)
        core.interactions.answer(earlier, {"decision": "allow", "comment": "можно"}, by=OWNER, interface="cli")
        ctx.approvals[stable_hash(action)] = {"decision": "allow", "comment": "можно", "by": {"kind": "human", "id": OWNER.id, "name": "Владелец"}, "interaction_id": earlier}
        direct = await core.registry.execute(tool.name, again, ctx)
        assert direct.ok and "Отправлено" in direct.output and core.interactions.pending() == []
        assert direct.data["response"]["created"] is False and direct.data["response"]["parent"] == head[:12] and cloud.gh_refs["feat/notes"] != head

        connector = core.connectors.get("github")
        for bad in ({"branch": "main"}, {"branch": "-delete"}, {"branch": "a..b"}, {"branch": "feat/x", "message": "  "}):
            data = {**args, **bad, "files": [{"path": "notes.txt", "content": "заметка\n"}]}
            with pytest.raises(ConnectorError) as refused:
                await connector.send("push_branch", data, idempotency_key=f"key-{bad['branch']}-{len(cloud.requests)}")
            assert refused.value.code == "connector.payload"
        moved = {**args, "branch": "moved", "message": "Гонка", "files": [{"path": "notes.txt", "content": "x"}]}
        await connector.send("push_branch", moved, idempotency_key="key-moved-1")
        foreign = "f" * 40
        cloud.gh_commits[foreign] = {"message": "чужой коммит", "tree": "t" * 40, "parents": [cloud.gh_refs["moved"]]}
        cloud.before_ref_write = lambda: cloud.gh_refs.__setitem__("moved", foreign)  # ветку продвинули, пока шла публикация
        with pytest.raises(ConnectorError) as clash:
            await connector.send("push_branch", {**moved, "message": "Поверх"}, idempotency_key="key-moved-2")
        assert clash.value.code == "connector.conflict" and cloud.gh_refs["moved"] == foreign
    finally:
        await core.close()
        await cloud.stop()


@async_test
async def test_github_token_added_from_the_interface_is_picked_up_without_restart(isolated_home, workdir):
    """Токен GitHub читается из хранилища при каждом запросе: записанный или сменённый владельцем после старта ядра —
    сразу в деле, без перезапуска (FR-ROLE-010)."""
    cloud = Cloud()
    await cloud.start()
    core = await core_of(isolated_home, cloud)
    try:
        _session, _task, ctx = work(core, workdir)
        seen = [None]

        async def read() -> str:
            assert (await core.registry.execute("github_get_file", {"path": "src/b.py"}, ctx)).ok
            seen[0] = next(row["authorization"] for row in reversed(cloud.requests) if row["path"].endswith("/contents/src/b.py"))
            return str(seen[0])

        assert await read() == f"Bearer {SECRET}"
        core.secrets.set("GITHUB_TOKEN", "gh-test-rotated-0002")
        assert await read() == "Bearer gh-test-rotated-0002"
        core.secrets.delete("GITHUB_TOKEN")
        assert await read() not in (f"Bearer {SECRET}", "Bearer gh-test-rotated-0002")  # дальше — переменные окружения или gh
    finally:
        await core.close()
        await cloud.stop()


@async_test
async def test_agent_write_tool_queues_a_proposal_and_the_person_decides(isolated_home, workdir):
    cloud = Cloud()
    await cloud.start()
    core = await core_of(isolated_home, cloud)
    try:
        session, _task, ctx = work(core, workdir)
        tool = core.registry.get("github_create_issue")
        request = core.registry.policy_request(tool.name, {"title": "Баг"}, ctx)
        assert request.risk_class == "external" and request.aspects.effect == "additive" and tool.deferred and tool.name in {spec.name for spec in core.registry.schemas(include_deferred=True)}
        result = await core.registry.execute(tool.name, {"title": "Баг"}, ctx)
        assert result.ok and "ждёт одобрения" in result.output and cloud.gh_issues == []  # агент не отправляет наружу напрямую (FR-TEAM-009)
        item = core.outbox.list()[0]
        assert item.needs_human and item.payload == {"title": "Баг"} and item.created_by.id == AGENT.id
        core.interactions.answer(item.interaction_id, {"decision": "allow"}, by=OWNER, interface="web")
        assert await core.outbox.flush() == 1 and core.outbox.get(item.id).sent and [issue["title"] for issue in cloud.gh_issues] == ["Баг"]  # ответ из любого интерфейса + фоновая отправка
        denied = await core.registry.execute(tool.name, {"title": "Ещё"}, ctx)
        assert denied.ok and core.outbox.list()[0].payload == {"title": "Ещё"}
        core.outbox.cancel(core.outbox.list()[0].id, OWNER)
        assert core.outbox.list()[0].status == "rejected" and len(cloud.gh_issues) == 1
    finally:
        await core.close()
        await cloud.stop()


@async_test
async def test_notify_and_task_actions_go_through_the_outbox_or_the_task_service(isolated_home, workdir):
    cloud = Cloud()
    await cloud.start()
    core = await core_of(isolated_home, cloud, {"effect": "allow", "tools": ["notify.send", "task.create"], "title": "Уведомления — можно"})
    try:
        session, task, ctx = work(core, workdir)
        sent = await core.procedures.actions.get("notify.send").handler(ctx, {"text": "Изменение готово", "kind": "task_done", "channels": ["web"]}, core)
        assert sent["ok"] and sent["status"] == "sent" and core.notifications.list(kind="task_done")[0].delivered_to == ["web"]
        again = await core.procedures.actions.get("notify.send").handler(ctx, {"text": "Изменение готово", "kind": "task_done", "channels": ["web"]}, core)
        assert again["id"] == sent["id"] and len(core.notifications.list(kind="task_done")) == 1  # тот же ключ — то же уведомление
        created = await core.procedures.actions.get("task.create").handler(ctx, {"kind": "outbox.conflict", "goal": "Разобраться", "assignee": "human"}, core)
        child = core.tasks.get(created["task"])
        assert created["ok"] and child.kind == "outbox.conflict" and child.parent_id == task.id and child.assignee_kind == "human" and not child.hidden
        assert core.procedures.actions.get("jira.create_issue") is not None and core.connectors.names() == ["confluence", "github", "jira", "notify"]
    finally:
        await core.close()
        await cloud.stop()


# --- шаг процедуры и слияние кандидатов ------------------------------------------------------------------------------------


@async_test
async def test_procedure_step_writes_only_through_the_outbox_and_survives_a_restart(isolated_home, workdir):
    cloud = Cloud()
    await cloud.start()
    core = await core_of(isolated_home, cloud)
    core2 = None
    manifest = {
        "id": "ships",
        "name": "Публикации",
        "version": "1.0.0",
        "description": "Проверки аутбокса.",
        "allowed_scopes": ["session", "project"],
        "resources": {"connectors": ["jira"]},
        "task_kinds": {"ship": {"title": "Публикация", "procedure": "ship"}},
        "validators": {"ok": {"type": "command", "run": "echo ok", "ok_exit": 0}},
        "procedures": {
            "ship": {
                "nodes": {
                    "epic": {"kind": "step", "executor": "code", "action": "jira.create_issue", "uses": "connector.jira", "via": "outbox", "title": "Сделать: {goal}", "key": "goal:{goal}"},
                    "check": {"kind": "gate", "validator": "ok"},
                },
                "edges": [{"from": "epic", "to": "check"}],
            }
        },
        "rules": [],
    }
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Работа")
        activated(core.frameworks, manifest)
        core.frameworks.install("ships", scope="session", scope_ref=session.id, by=OWNER)
        task = core.tasks.create(goal="Выпустить", session_id=session.id, actor=OWNER, kind="ship")
        result = await core.loop.run(RunRequest(session_id=session.id, task_id=task.id, text="Выпустить", actor=OWNER, interface="cli", workspace_root=workdir, wait=False))
        run = core.procedures.get(core.tasks.get(task.id).procedure_run_id)
        assert run.status == WAITING and run.awaiting["kind"] == "outbox" and run.awaiting["node"] == "epic" and "ждёт человека на узле «epic»" in result.text
        assert core.tasks.get(task.id).status == TaskStatus.IN_PROGRESS and cloud.posts("/issue") == []  # до одобрения наружу ничего не ушло
        pending = core.interactions.pending(session.id)
        assert len(pending) == 1 and pending[0].id == run.awaiting["interaction_id"]
        with pytest.raises(HumanOnly):
            core.interactions.answer(pending[0].id, {"decision": "allow"}, by=AGENT)
        await core.close()  # процесс умер, пока шаг ждал одобрения: ожидание переживает перезапуск (NFR-004)
        core2 = await core_of(isolated_home, cloud)
        assert (await core2.start())["resumed_procedures"] == [run.id]
        await asyncio.sleep(0.2)
        assert core2.procedures.get(run.id).status == WAITING and cloud.posts("/issue") == []
        core2.interactions.answer(pending[0].id, {"decision": "allow", "comment": "можно"}, by=OWNER, interface="cli")
        done = await settle(core2, run.id)
        assert done.status == COMPLETED and core2.tasks.get(task.id).status == TaskStatus.DONE
        step = [step for step in core2.procedures.steps(run.id) if step["node_id"] == "epic"][-1]  # первая попытка остановлена в ожидании, вторая — дошла до отправки
        assert step["outputs"]["key"] == "T-1" and step["outputs"]["status"] == "sent" and cloud.issues[0]["fields"]["summary"] == "Сделать: Выпустить"
        items = core2.outbox.list()
        assert len(items) == 1 and items[0].sent and items[0].gate_result["decision"] == "allow" and kinds(core2) == ["proposed", "awaiting_approval", "approved", "sent"]
    finally:
        if core2 is not None:
            await core2.close()
        else:
            await core.close()
        await cloud.stop()


def test_manifest_requires_outbox_for_connector_actions_and_accepts_gate_and_key():
    step = {"kind": "step", "executor": "code", "action": "jira.create_issue", "uses": "connector.jira", "via": "outbox", "gate": "auto", "key": "change:{change}"}
    manifest = {
        "id": "ships",
        "name": "Публикации",
        "version": "1.0.0",
        "description": "Проверки аутбокса.",
        "allowed_scopes": ["session"],
        "resources": {"connectors": ["jira"]},
        "task_kinds": {"ship": {"title": "Публикация", "procedure": "ship"}},
        "validators": {"ok": {"type": "command", "run": "echo ok"}},
        "procedures": {"ship": {"inputs": ["change"], "nodes": {"epic": step, "check": {"kind": "gate", "validator": "ok"}}, "edges": [{"from": "epic", "to": "check"}]}},
        "rules": [],
    }
    assert validate(manifest) == []
    problems = validate({**manifest, "procedures": {"ship": {**manifest["procedures"]["ship"], "nodes": {"epic": {key: value for key, value in step.items() if key != "via"}, "check": {"kind": "gate", "validator": "ok"}}}}})
    assert [problem.path for problem in problems] == ["/procedures/ship/nodes/epic/via"]  # шаг с действием коннектора обязан идти через аутбокс
    misplaced = validate({**manifest, "procedures": {"ship": {**manifest["procedures"]["ship"], "nodes": {"prepare": {"kind": "step", "executor": "code", "run": "echo ok", "gate": "auto"}, "epic": step, "check": {"kind": "gate", "validator": "ok"}}, "edges": [{"from": "prepare", "to": "epic"}, {"from": "epic", "to": "check"}]}}})
    assert [problem.path for problem in misplaced] == ["/procedures/ship/nodes/prepare/gate"]


def test_parallel_candidates_merge_disjoint_lines_and_clash_on_one_line(tmp_path):
    base = "## Задачи\n\n- [ ] 1.1 Первый\n- [ ] 1.2 Второй\n- [ ] 1.3 Третий\n"
    left = base.replace("- [ ] 1.1", "- [x] 1.1")
    right = base.replace("- [ ] 1.2", "- [x] 1.2")
    assert merge3(base, left, right) == "## Задачи\n\n- [x] 1.1 Первый\n- [x] 1.2 Второй\n- [ ] 1.3 Третий\n"
    assert merge3(base, left, base.replace("Первый", "Изменён")) is None  # обе правки задели одну строку
    assert merge3("a\nb\n", "a\nX\nb\n", "a\nb\nY\n") == "a\nX\nb\nY\n"  # вставки в разных местах сливаются
    assert merge3("a\n", "a\nX\n", "a\nY\n") is None  # вставки в одну точку — конфликт
    target, one, two = (tmp_path / name for name in ("target", "one", "two"))
    for path in (target, one, two):
        write(path / "tasks.md", base)
        write(path / "notes.txt", "заметки\n")
    initial = _state(target)
    write(one / "tasks.md", left)
    (one / "notes.txt").unlink()
    write(two / "tasks.md", right)
    preimages: dict[str, str] = {}
    assert _apply_delta(one, target, initial, _state(one), preimages) == [] and (target / "notes.txt").exists() is False
    assert _apply_delta(two, target, initial, _state(two), preimages) == [] and (target / "tasks.md").read_text("utf-8") == "## Задачи\n\n- [x] 1.1 Первый\n- [x] 1.2 Второй\n- [ ] 1.3 Третий\n"
    write(one / "tasks.md", base.replace("Третий", "Мой вариант"))
    write(two / "tasks.md", base.replace("Третий", "Чужой вариант"))
    (one / "notes.txt").write_text("заметки\n", encoding="utf-8")
    (two / "notes.txt").write_text("заметки\n", encoding="utf-8")
    initial = _state(target)  # новый раунд: исходник — текущее состояние рабочего дерева
    fresh: dict[str, str] = {}
    assert _apply_delta(one, target, initial, _state(one), fresh) == []
    assert _apply_delta(two, target, initial, _state(two), fresh) == ["tasks.md"] and "Мой вариант" in (target / "tasks.md").read_text("utf-8")


# --- сквозной: пример sdd-openspec ----------------------------------------------------------------------------------------


async def sdd_model(body: dict[str, Any]) -> dict[str, Any]:
    """Модель для сквозного прогона: пишет файлы изменения по заданию шага draft, остальные шаги — текстом."""
    said = " ".join(str(message.get("content") or "") for message in body["messages"] if isinstance(message.get("content"), str))
    if "Оцени требования изменения" in said:
        return gw.text(json.dumps({"verifiable": 0.95, "unambiguous": 0.9, "testable": 0.95, "scoped": 0.9, "comment": "ок"}))
    if "Составь изменение OpenSpec" in said:
        if any(message.get("role") == "tool" for message in body["messages"]):
            return gw.text("Изменение составлено.")
        files = {"proposal.md": PROPOSAL, "design.md": DESIGN, "specs/auth/spec.md": SPEC_AUTH, "tasks.md": TASKS}
        return gw.tool_calls(*[("fs_write", {"path": f"openspec/changes/login/{path}", "content": content}) for path, content in files.items()])
    if "Изучи проект" in said:
        return gw.text("Осмотрел проект: модуль auth, файл openspec/specs/auth/spec.md.")
    if "Реализуй пункт" in said:
        return gw.text("Пункт реализован, тесты зелёные.")
    if "Проверь изменение" in said:
        return gw.text("Замечаний нет.")
    return gw.text("Готово.")


@async_test
async def test_example_sdd_openspec_runs_end_to_end(isolated_home, workdir):
    write(workdir / "openspec" / "specs" / "auth" / "spec.md", MAIN_AUTH)
    git(workdir, "init", "-q")
    git(workdir, "add", "-A")
    git(workdir, "commit", "-q", "-m", "init")
    cloud = Cloud()
    await cloud.start()
    server = gw.MockGateway(embed_dim=32)
    url = await server.start()
    server.fallback = gw.handler(sdd_model)
    core = CoreServices.create(CoreConfig.from_dict({"gateway": {"url": url, "autostart": False, "retries": 0, "backoff_s": 0.0, "timeout_s": 30.0}}, home=isolated_home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG))
    core2 = None
    try:
        cloud.attach(core)
        core.frameworks.register(EXAMPLE, by=OWNER)
        assert core.frameworks.validate("sdd-openspec") == [], [str(problem) for problem in core.frameworks.validate("sdd-openspec")]
        assert "через аутбокс (гейт: детерминированный, без вопроса)" in " ".join(core.frameworks.trust_summary("sdd-openspec")["commands"])
        core.frameworks.activate("sdd-openspec", by=OWNER)
        project = core.projects.register(workdir, name="приложение")  # пример допускает только область проекта
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="SDD", project_id=project.id)
        core.frameworks.install("sdd-openspec", scope="project", scope_ref=project.id, params={"jira_project": "SDD", "confluence_space": "SDD", "reviewer_model": "fast", "engineer_model": "fast", "verify_command": "echo ok"}, by=OWNER)
        task = core.tasks.create(goal="Вход по почте", session_id=session.id, actor=OWNER, kind="openspec.change", meta={"inputs": {"change": "login"}})
        result = await core.loop.run(RunRequest(session_id=session.id, task_id=task.id, text="Вход по почте", actor=OWNER, interface="cli", workspace_root=workdir, wait=False))
        run = core.procedures.get(core.tasks.get(task.id).procedure_run_id)
        assert run.status == WAITING and run.awaiting["kind"] == "hitl" and run.awaiting["node"] == "review_proposal"  # предложение составлено и проверено кодом — ждёт человека
        for gate in ("validate", "specs_untouched", "coverage", "quality"):
            record = run.nodes[gate]
            assert record["verdict"] == "pass", (gate, record)
        assert "Email login" in (workdir / "openspec" / "changes" / "login" / "specs" / "auth" / "spec.md").read_text("utf-8") and cloud.posts("/issue") == []  # до принятия предложения эпика нет

        async def answer_as_human() -> None:
            while True:
                for interaction in core.interactions.pending(session.id):
                    marks = [{"id": item["id"], "checked": True} for item in interaction.payload.get("items") or []]
                    core.interactions.answer(interaction.id, {"decision": "approve", "items": marks, "comment": "принято"}, by=OWNER, interface="cli")
                await core.hooks.drain()  # декларативные хуки примера: событие журнала → действие
                await asyncio.sleep(0.05)

        core.hooks.attach()
        answering = asyncio.get_running_loop().create_task(answer_as_human())
        try:
            done = await settle(core, run.id, timeout=90)
        finally:
            answering.cancel()
        await core.hooks.drain()  # событие узла может попасть в шину уже после того, как экземпляр покинул активные статусы
        for _attempt in range(200):  # одобренное отправляется в фоне — дождаться, пока хук дойдёт до отправки
            if all(item.status == "sent" for item in core.outbox.list()):
                break
            await core.outbox.flush()
            await asyncio.sleep(0.05)
        assert done.status == COMPLETED and core.tasks.get(task.id).status == TaskStatus.DONE, done.to_dict()
        assert done.nodes["approve_change"]["actor"][0] == "human" and done.nodes["publish"]["output"]["ok"] and done.nodes["close_epic"]["output"]["status"] == "sent"
        # Jira: эпик создан по ключу изменения, закрыт тем же ключом; Confluence: страница возможности
        assert [issue["fields"]["summary"] for issue in cloud.issues] == ["Изменение «login»"] and cloud.issues[0]["fields"]["issuetype"] == {"name": "Epic"} and cloud.issues[0]["fields"]["status"]["name"] == "Done"
        assert any(label.startswith("chebubryator3000-") for label in cloud.issues[0]["fields"]["labels"]) and [page["title"] for page in cloud.pages] == ["Спеки после изменения «login»"] and "Вход по почте" in cloud.pages[0]["body"]["wiki"]["value"]
        items = {item.action: item for item in core.outbox.list()}  # по действию: хук комментария мог обработаться уже после конца экземпляра — тогда он в списке первый
        assert {name: (item.status, item.gate_result["kind"]) for name, item in items.items()} == {"transition": ("sent", "auto"), "upsert_page": ("sent", "auto"), "comment": ("sent", "auto"), "create_issue": ("sent", "auto")}
        assert items["create_issue"].idempotency_key == "change:login" and items["transition"].payload["issue"] == "T-1" and kinds(core).count("sent") == 4
        assert items["comment"].payload == {"issue": "T-1", "body": "Изменение «login» принято человеком"} and [comment["body"] for comment in cloud.comments] == ["Изменение «login» принято человеком"]  # хук фреймворка: принятое изменение — комментарий в эпик Jira через аутбокс
        # задачи из tasks.md — без вызова модели; отметки — после пройденного гейта каждой задачи; спеки слиты архивом
        children = core.tasks.list(hidden=False, parent_id=task.id)
        assert sorted(child.meta["openspec"]["task"] for child in children) == ["1.1", "1.2", "1.3"] and all(child.kind == "openspec.task" and child.status == TaskStatus.DONE for child in children)  # каждый пункт закрыт своим гейтом, в том числе «отмеченный вручную» 1.3
        assert all(core.tasks.gate_results(child.id) for child in children) and [step["node_id"] for step in core.procedures.steps(core.tasks.get(children[0].id).procedure_run_id)] == ["implement", "tests"]
        archived = next((workdir / "openspec" / "changes" / "archive").iterdir())
        assert archived.name.endswith("-login") and "- [x] 1.1" in (archived / "tasks.md").read_text("utf-8") and "- [x] 1.2" in (archived / "tasks.md").read_text("utf-8")
        merged = (workdir / "openspec" / "specs" / "auth" / "spec.md").read_text("utf-8")
        assert "Email login" in merged and "30 minutes" in merged and "Password recovery" in merged and "20 minutes" not in merged
        assert not (workdir / "openspec" / "changes" / "login").exists() and SECRET not in journal_text(core)
    finally:
        if core2 is not None:
            await core2.close()
        else:
            await core.close()
        await server.stop()
        await cloud.stop()
