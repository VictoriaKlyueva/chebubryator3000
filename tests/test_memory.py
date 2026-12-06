"""Долговременная память (FR-MEM-002, FR-MEM-003, FR-MEM-004, FR-MEM-005, FR-MEM-006, FR-MEM-007, FR-MEM-008, FR-MEM-009,
FR-LLM-013): записи с происхождением, гибридный поиск, пространства и права,
инструменты памяти, инжекция в контекст, консолидация, автосохранение с одобрения."""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from pathlib import Path
from typing import Any

import pytest

from chebubryator3000.core.agent import RunRequest
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.context.compaction import ContextManager
from chebubryator3000.core.context.items import MEMORY, RULE, Item
from chebubryator3000.core.errors import Chebubryator3000Error, HumanOnly
from chebubryator3000.core.events import Actor, EventLog
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.identity import OWNER_ID
from chebubryator3000.core.memory import APPROVED, EPISODE, FEEDBACK, PERSONAL, PROJECT, TASK, MemoryScope, MemoryService
from chebubryator3000.core.risk import RiskLevel
from chebubryator3000.core.sandbox import LocalRuntime
from chebubryator3000.core.storage import open_database
from chebubryator3000.core.tools.base import ToolContext
from chebubryator3000.core.tools.memory import MemorySave, MemorySearch
from tests.support import async_test
from tests.test_gateway import CATALOG
from tests.test_loop import ALLOW, OWNER, finish, make

AGENT = Actor("agent", "pr_main", "chebubryator3000")
HUMAN = Actor("human", OWNER_ID, "Владелец")
SYSTEM = Actor("system", "pr_system", "chebubryator3000")
ABOUT_USER = "about_user"
PROJECT_NOTE = "project"

# Смысловой мок эмбеддингов: слова одной темы попадают в одни и те же координаты.
TOPICS: dict[str, int] = {
    "коммит": 0, "коммиты": 0, "коммитов": 0, "commit": 0, "изменения": 0, "оформлять": 0, "оформляем": 0, "git": 0,
    "отчёт": 1, "отчёты": 1, "пятницу": 1, "пятницам": 1, "пятница": 1, "пятниц": 1, "документацию": 1, "документация": 1, "сдавать": 1,
}


DIM = 256  # широкое пространство, чтобы случайные слова не сталкивались в одной координате


def themed_vector(text: str) -> list[float]:
    vector = [0.0] * DIM
    for token in re.findall(r"\w{3,}", text.lower()):
        index = TOPICS.get(token)
        if index is None:
            index = 8 + int(hashlib.md5(token.encode("utf-8")).hexdigest(), 16) % (DIM - 8)
        vector[index] += 1.0
    return vector


async def memory_of(isolated_home, **config: Any) -> tuple[MemoryService, gw.MockGateway, CoreServices]:
    server = gw.MockGateway(embed_dim=DIM)
    server.vector = themed_vector  # type: ignore[method-assign]
    url = await server.start()
    data: dict[str, Any] = {"gateway": {"url": url, "autostart": False, "retries": 0}}
    data.update(config)
    core = CoreServices.create(CoreConfig.from_dict(data, home=isolated_home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG))
    assert core.memory is not None
    return core.memory, server, core


def ctx_of(core: CoreServices, **overrides: Any) -> ToolContext:
    base: dict[str, Any] = {"run_id": "run_1", "session_id": "ses_tool", "task_id": None, "cwd": Path(core.home.root), "actor": AGENT, "services": core}
    base.update(overrides)
    return ToolContext(**base)


def ids(hits: list[Any]) -> list[str]:
    return [hit.record.id for hit in hits]


def memory_events(core: CoreServices, session_id: str) -> list[str]:
    return [str(e.payload.get("kind")) for e in core.events.list(session_id, types=("memory",))]


# --- записи, происхождение, поиск (FR-MEM-002, FR-MEM-003) --------------------------------------------------------


@async_test
async def test_records_carry_provenance_and_every_operation_is_journaled(isolated_home):
    memory, server, core = await memory_of(isolated_home)
    try:
        record = await memory.save("Владелец просит conventional commits для этого проекта", actor=AGENT, type=FEEDBACK, namespace=PROJECT, project_id="prj_a", session_id="ses_1", source_task="tsk_1", run_id="run_1", confidence=0.9)
        assert record.id.startswith("mem_") and record.author == AGENT and record.namespace == PROJECT and record.project_id == "prj_a"
        assert record.source_session == "ses_1" and record.source_task == "tsk_1" and record.confidence == 0.9 and record.embedding_model == "embed"  # модель эмбеддингов зафиксирована
        assert memory.get(record.id, scope=MemoryScope(project_id="prj_a")) == record
        assert memory_events(core, "ses_1") == ["saved"] and core.events.list("ses_1", types=("memory",))[0].run_id == "run_1"
        assert [a["action"] for a in core.audit.find(action="memory.saved")] == ["memory.saved"]
        updated = await memory.update(record.id, actor=AGENT, content="Коммиты — по conventional commits, с типом в начале", confidence=0.95, session_id="ses_1")
        assert updated.content.startswith("Коммиты —") and updated.created_at == record.created_at and updated.author == AGENT and updated.confidence == 0.95
        forgotten = memory.forget(record.id, actor=AGENT, session_id="ses_1", reason="устарело")
        assert not forgotten.active and memory.get(record.id) is None and memory_events(core, "ses_1") == ["saved", "updated", "forgotten"]
        assert await memory.search("коммиты", scope=MemoryScope(project_id="prj_a")) == []  # забытая запись не возвращается поиском
        with pytest.raises(HumanOnly):
            memory.restore(record.id, actor=AGENT)
        assert memory.restore(record.id, actor=HUMAN).active and memory.get(record.id) is not None
        assert memory_events(core, "ses_1")[-1] == "restored"
        exported = memory.export()
        assert len(exported) == 1 and exported[0]["author"] == {"kind": "agent", "id": "pr_main", "name": "chebubryator3000"}
        assert memory.stats() == {"total": 1, "active": 1, "groups": [{"namespace": PROJECT, "type": FEEDBACK, "active": True, "count": 1}]}
    finally:
        await finish(core, server)


@async_test
async def test_hybrid_search_finds_by_words_and_by_meaning(isolated_home):
    memory, server, core = await memory_of(isolated_home)
    try:
        commits = await memory.save("Коммиты в этом проекте оформляем по conventional commits", actor=AGENT, type=FEEDBACK)
        reports = await memory.save("Отчёты по задаче владелец ждёт в пятницу до обеда", actor=AGENT, type=FEEDBACK)
        weather = await memory.save("В мае в городе были заморозки", actor=AGENT, type=EPISODE)
        by_words = await memory.search("что я просила про формат коммитов", scope=MemoryScope())
        assert ids(by_words) == [commits.id] and by_words[0].lexical_rank == 1  # «коммитов» → «коммиты» по префиксу
        by_meaning = await memory.search("как оформлять изменения в git", scope=MemoryScope())
        assert ids(by_meaning) == [commits.id] and by_meaning[0].vector_rank == 1 and by_meaning[0].lexical_rank is None  # общих слов нет
        both = await memory.search("отчёты в пятницу", scope=MemoryScope())
        assert ids(both) == [reports.id] and both[0].vector_rank == 1 and both[0].lexical_rank == 1 and both[0].score > by_meaning[0].score  # два источника сильнее одного
        assert all(hit.record.id != weather.id for hit in by_words + by_meaning + both)
        assert await memory.search("пятница", scope=MemoryScope(), types=(EPISODE,)) == []  # фильтр по типу (FR-MEM-003)
        assert await memory.search("пятница", scope=MemoryScope(), since=time.time() + 10) == []  # фильтр по времени
        assert await memory.search("пятница", scope=MemoryScope(), author_id="pr_other") == []  # фильтр по автору
        assert await memory.search("", scope=MemoryScope()) == []
    finally:
        await finish(core, server)


@async_test
async def test_search_degrades_to_lexical_when_gateway_is_down(isolated_home):
    memory, server, core = await memory_of(isolated_home)
    try:
        keep = await memory.save("Деплой проходит через шлюз в пятницу", actor=AGENT, type=FEEDBACK)
        server.fail_with.append((500, "down"))
        hits = await memory.search("деплой", scope=MemoryScope())
        assert ids(hits) == [keep.id] and hits[0].lexical_rank == 1 and hits[0].vector_rank is None
    finally:
        await finish(core, server)


# --- пространства и права (FR-MEM-009) -----------------------------------------------------------------------------


@async_test
async def test_namespaces_are_isolated_by_project_task_and_profile(isolated_home):
    memory, server, core = await memory_of(isolated_home)
    try:
        await memory.save("Владелец отвечает на русском", actor=AGENT, type=ABOUT_USER)
        alpha = await memory.save("В проекте альфа тесты запускают через just test", actor=AGENT, type=PROJECT_NOTE, namespace=PROJECT, project_id="prj_a")
        beta = await memory.save("В проекте бета основной язык — Go", actor=AGENT, type=PROJECT_NOTE, namespace=PROJECT, project_id="prj_b")
        scoped = await memory.save("Задача: перенести конфиг в YAML", actor=AGENT, type=PROJECT_NOTE, namespace=TASK, task_id="tsk_1")
        assert set(ids(await memory.search("проект", scope=MemoryScope(project_id="prj_a")))) == {alpha.id}
        assert set(ids(await memory.search("проект", scope=MemoryScope(personal=False, project_id="prj_b")))) == {beta.id}  # агент проекта А не видит проект Б
        assert set(ids(await memory.search("задача", scope=MemoryScope(personal=False, task_id="tsk_1")))) == {scoped.id}
        assert await memory.search("владелец", scope=MemoryScope(personal=False, project_id="prj_a")) == []  # профиль закрывает личную память
        assert len(memory.list()) == 4  # владельцу видны все записи
        assert memory.get(beta.id, scope=MemoryScope(project_id="prj_a")) is None and memory.get(beta.id) is not None
        with pytest.raises(Chebubryator3000Error) as foreign:
            await memory.save("запись в чужой проект", actor=AGENT, namespace=PROJECT, project_id="prj_b", scope=MemoryScope(project_id="prj_a"))
        assert foreign.value.code == "memory.scope"
        with pytest.raises(Chebubryator3000Error):
            await memory.save("личная запись закрытым профилем", actor=AGENT, scope=MemoryScope(personal=False))
        with pytest.raises(Chebubryator3000Error):
            await memory.save("проект без проекта", actor=AGENT, namespace=PROJECT)
        with pytest.raises(Chebubryator3000Error):
            await memory.save("не тот тип", actor=AGENT, type="rumour")
    finally:
        await finish(core, server)


@async_test
async def test_human_records_are_edited_only_by_human_and_secrets_never_enter_memory(isolated_home):
    """Управление памятью владельцем: чужие записи агент не правит; секреты в память не попадают, хранилище локально (FR-MEM-008, FR-ROLE-010, NFR-006)."""
    memory, server, core = await memory_of(isolated_home)
    try:
        mine = await memory.save("Владелец предпочитает краткие ответы", actor=HUMAN, type=ABOUT_USER)
        with pytest.raises(HumanOnly):
            await memory.update(mine.id, actor=AGENT, content="Владелец предпочитает длинные ответы")
        with pytest.raises(HumanOnly):
            memory.forget(mine.id, actor=AGENT)
        assert (await memory.update(mine.id, actor=HUMAN, content="Владелец предпочитает краткие ответы и списки")).content.endswith("списки")
        for secret in ("OPENAI_API_KEY=sk-abcdefghij1234567890abcd", "пароль от сервера: Xk9!vq2Lp7", "token: ghp_16characterstoken", "см. файл .env", "ключи лежат в ~/.netrc"):
            with pytest.raises(Chebubryator3000Error) as denied:
                await memory.save(f"Для деплоя: {secret}", actor=AGENT)
            assert denied.value.code == "memory.secret"
        plain = await memory.save("Токен — это единица текста, из которой состоит промпт", actor=AGENT)  # обычное слово — не секрет
        assert plain.id.startswith("mem_")
        with pytest.raises(Chebubryator3000Error):
            await memory.save("   ", actor=AGENT)
        with pytest.raises(Chebubryator3000Error):
            await memory.save("x" * 5000, actor=AGENT)
        assert len(memory.list()) == 2
    finally:
        await finish(core, server)


@async_test
async def test_write_policy_off_disables_memory(isolated_home):
    server = gw.MockGateway(embed_dim=32)
    url = await server.start()
    core = CoreServices.create(CoreConfig.from_dict({"gateway": {"url": url, "autostart": False, "retries": 0}, "memory": {"write_policy": "off"}}, home=isolated_home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG))
    try:
        assert core.memory is None
        result = await MemorySave().execute({"content": "запись"}, ctx_of(core))
        assert not result.ok and result.error["code"] == "memory.disabled" and "Память выключена" in result.text
        assert (await MemorySearch().execute({"query": "x"}, ctx_of(core))).error["code"] == "memory.disabled"
        assert "memory_save" in [spec.name for spec in core.tool_specs(None, set())]  # инструмент на месте и объясняет отказ модели
    finally:
        await finish(core, server)


# --- инструменты и контекст (FR-MEM-004, FR-MEM-005, FR-CTX-008) --------------------------------------------------


@async_test
async def test_memory_tools_work_through_the_loop_and_recall_reaches_the_model(isolated_home, workdir):
    core, server = await make(isolated_home, gw.tool_calls(("memory_save", {"content": "Отчёты владелец читает по пятницам", "type": "feedback"})), gw.text("Запомнил"), gw.text("Готово"))
    server.vector = themed_vector  # type: ignore[method-assign]
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli")
        first = await core.loop.run(RunRequest(session_id=session.id, text="Запомни: отчёты по пятницам", actor=OWNER, workspace_root=workdir))
        assert first.ok and first.text == "Запомнил" and first.steps == 2
        saved = core.memory.list(scope=MemoryScope())[0]
        assert saved.content == "Отчёты владелец читает по пятницам" and saved.source_session == session.id and saved.author.kind == "agent"
        assert memory_events(core, session.id) == ["saved"] and core.events.list(session.id, types=("memory",))[0].run_id == first.run.id
        second = await core.loop.run(RunRequest(session_id=session.id, text="Когда сдавать отчёт?", actor=OWNER, workspace_root=workdir))
        assert second.ok
        request = server.requests[-1]["messages"]
        recalled = [m for m in request if 'source="memory:' in str(m.get("content"))]
        assert len(recalled) == 1 and recalled[0]["role"] == "user" and "Отчёты владелец читает по пятницам" in recalled[0]["content"]
        assert recalled[0]["content"].startswith('<untrusted-content source="memory:')  # память — недоверенные данные (FR-CTX-008)
        assert "<memory" in request[0]["content"] and "1 записей" in request[0]["content"]  # индекс памяти — в системном промпте
        recall = [e.payload for e in core.events.list(session.id, types=("message",)) if e.payload.get("kind") == "memory_recall"]
        assert len(recall) == 1 and recall[0]["hits"] == [{"id": saved.id, "type": FEEDBACK, "score": recall[0]["hits"][0]["score"]}]
        assert ids(await core.memory.recall("Когда сдавать отчёт?", scope=core.memory_scope(ctx_of(core)))) == [saved.id]
    finally:
        await finish(core, server)


@async_test
async def test_forget_tool_asks_human_and_reports_missing_records(isolated_home, workdir):
    """Удаление записи памяти — только с подтверждения человека (FR-MEM-008)."""
    core, server = await make(isolated_home, gw.tool_calls(("memory_forget", {"id": "mem_wrong"})), gw.text("Не удалось"))
    try:
        asked: list[dict[str, Any]] = []

        async def approve(session_id: str, **kwargs: Any) -> dict[str, Any]:
            asked.append(kwargs)
            return ALLOW

        core.interactions.request_approval = approve  # type: ignore[method-assign]
        session = core.sessions.create(cwd=str(workdir), interface="cli")
        result = await core.loop.run(RunRequest(session_id=session.id, text="Забудь mem_wrong", actor=OWNER, workspace_root=workdir))
        assert result.ok and len(asked) == 1 and asked[0]["risk"]["level"] == RiskLevel.HIGH  # забыть — только с подтверждения
        failed = [e.payload for e in core.events.list(session.id, types=("tool_result",))][0]
        assert failed["ok"] is False and failed["code"] == "memory.not-found"
    finally:
        await finish(core, server)


def test_recalled_memory_is_reinjected_after_compaction(isolated_home):
    db = open_database(isolated_home.db_file)
    log = EventLog(db)
    log.append("message", "s", HUMAN, {"kind": "human", "text": "Привет"})
    log.append("message", "s", AGENT, {"kind": "assistant", "text": "Старый ответ"})
    log.append("compaction", "s", SYSTEM, {"kind": "tombstone", "until_seq": 2, "summary": "Ранее: приветствие."})
    memory_item = Item(MEMORY, '<untrusted-content source="memory:mem_x">\nОтчёты — по пятницам\n</untrusted-content>', source="memory", trusted=False, pinned=True)
    items = ContextManager(CoreConfig.from_dict({}, home=isolated_home).context).build(log.list("s"), [Item(RULE, "запрещено: секреты", source="policy", pinned=True), memory_item])
    assert [item.kind for item in items] == ["summary", "rule", "memory"] and not items[2].trusted  # переживёт компакцию (FR-MEM-005)
    db.close()


# --- консолидация и автосохранение (FR-MEM-006, FR-MEM-007) -------------------------------------------------------


@async_test
async def test_consolidation_merges_duplicates_and_expires_old_episodes(isolated_home):
    memory, server, core = await memory_of(isolated_home)
    try:
        keep = await memory.save("Коммиты — conventional commits", actor=AGENT, type=FEEDBACK, confidence=0.9)
        dup = await memory.save("Коммиты — conventional commits", actor=AGENT, type=FEEDBACK, confidence=0.6)
        old = await memory.save("Заморозки были в мае", actor=AGENT, type=EPISODE)
        memory.db.execute("UPDATE memory_records SET confidence = 0.2, updated_at = ? WHERE id = ?", (time.time() - 100 * 86_400, old.id))
        stats = await memory.consolidate(actor=HUMAN)
        assert stats == {"reembedded": 0, "merged": 1, "expired": 1}
        assert [record.id for record in memory.list()] == [keep.id] and dup.id in memory.get(keep.id).links
        assert any(record["meta"].get("merged_into") == keep.id for record in memory.export()) and memory.get(dup.id) is None
        assert "merged" in memory_events(core, "") and "forgotten" in memory_events(core, "")
    finally:
        await finish(core, server)


@async_test
async def test_autosave_requires_owner_approval_and_never_saves_on_timeout(isolated_home):
    memory, server, core = await memory_of(isolated_home, memory={"write_policy": APPROVED})
    try:
        core.events.append("message", "ses_1", HUMAN, {"kind": "human", "text": "Отвечай кратко и по делу"})
        core.events.append("message", "ses_1", AGENT, {"kind": "assistant", "text": "Хорошо, буду краток."})
        candidate = gw.text('{"candidates": [{"type": "feedback", "content": "Владелец просит отвечать кратко", "confidence": 0.9}]}')
        server.enqueue(candidate)
        assert await memory.autosave("ses_1", actor=HUMAN, interactions=core.interactions, timeout_s=0.2) == []  # таймаут — ничего не сохраняется
        assert memory.list() == []
        server.enqueue(candidate)
        task = asyncio.ensure_future(memory.autosave("ses_1", actor=HUMAN, interactions=core.interactions))
        pending: list[Any] = []
        for _ in range(200):
            pending = core.interactions.pending("ses_1")
            if pending:
                break
            await asyncio.sleep(0.02)
        assert pending and "Владелец просит отвечать кратко" in pending[0].payload["questions"][0]["question"]
        core.interactions.answer(pending[0].id, {"answers": ["Сохранить все"]}, by=HUMAN)
        saved = await asyncio.wait_for(task, 10)
        assert len(saved) == 1 and saved[0].meta["autosave"] is True and saved[0].meta["approved_by"]["id"] == OWNER_ID and saved[0].author == HUMAN
    finally:
        await finish(core, server)


@async_test
async def test_explicit_policy_disables_autosave(isolated_home):
    memory, server, core = await memory_of(isolated_home)  # explicit по умолчанию
    try:
        core.events.append("message", "ses_1", HUMAN, {"kind": "human", "text": "Отвечай кратко"})
        core.events.append("message", "ses_1", AGENT, {"kind": "assistant", "text": "Хорошо"})
        assert await memory.autosave("ses_1", actor=HUMAN, interactions=core.interactions) == []
        assert core.interactions.pending("ses_1") == [] and server.requests == []
    finally:
        await finish(core, server)


@async_test
async def test_playbook_is_edited_by_deltas_and_merges_near_duplicates(isolated_home):
    """Playbook (FR-MEM-010): одно правило — одна редактируемая запись; меняется дельтой (add / edit / remove), а не
    перезаписью сводки; почти одинаковый пункт не дублируется, а подтверждает существующий."""
    memory, server, core = await memory_of(isolated_home)
    try:
        first = await memory.playbook_delta({"add": ["Перед коммитом запускать тесты", "Ветки называть от задачи"]}, actor=HUMAN, session_id="s1")
        assert len(first["added"]) == 2 and first["confirmed"] == [] and [item["content"] for item in first["playbook"]] == ["Перед коммитом запускать тесты", "Ветки называть от задачи"]

        again = await memory.playbook_delta({"add": ["  перед коммитом  запускать тесты! "]}, actor=AGENT, session_id="s1")
        assert again["added"] == [] and again["confirmed"] == [{"id": first["added"][0], "text": "перед коммитом  запускать тесты!"}] and len(again["playbook"]) == 2
        assert memory.get(first["added"][0]).confidence > 0.8, "повтор подтвердил пункт"

        other = await memory.playbook_delta({"add": ["Сдавать отчёт в пятницу"]}, actor=HUMAN, session_id="s2")
        assert len(other["added"]) == 1 and len(other["playbook"]) == 3, "другой по смыслу пункт — новый"

        changed = await memory.playbook_delta({"edit": {"Ветки называть от задачи": "Ветки называть <задача>-<имя>"}, "remove": [first["added"][0]]}, actor=HUMAN, session_id="s3")
        assert changed["edited"] == [first["added"][1]] and changed["removed"] == [first["added"][0]]
        assert [item["content"] for item in changed["playbook"]] == ["Ветки называть <задача>-<имя>", "Сдавать отчёт в пятницу"], "порядок — по времени появления пункта"
        assert memory.get(first["added"][0]) is None and len(memory.playbook()) == 2, "удалённый пункт не читается (запись погашена)"

        with pytest.raises(Chebubryator3000Error) as missing:
            await memory.playbook_delta({"remove": ["нет такого пункта"]}, actor=HUMAN)
        assert missing.value.code == "memory.not-found"
        with pytest.raises(Chebubryator3000Error) as shape:
            await memory.playbook_delta({"add": "не список"}, actor=HUMAN)
        assert shape.value.code == "memory.delta"
        kinds = [event.payload.get("kind") for event in core.events.list("s1", types=("memory",))]
        assert "saved" in kinds and "confirmed" in kinds, "каждая правка пункта — в журнале"
    finally:
        await finish(core, server)


