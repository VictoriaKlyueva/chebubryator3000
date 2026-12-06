"""Откат и ветвление разговора (FR-CORE-030): отменённые ходы уходят из контекста, но остаются в журнале; агент не
откатывает свой контекст сам; ветка копирует действующую историю; файлы возвращаются только по явному решению человека."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from chebubryator3000.core.agent import RunRequest
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.conversation import ConversationError
from chebubryator3000.core.events import Actor
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.sandbox import LocalRuntime
from tests.support import async_test
from tests.test_gateway import CATALOG
from tests.test_loop import OWNER, finish
from tests.test_workspace import repo

AGENT = Actor("agent", "pr_main", "chebubryator3000")


async def make(home: Any, *replies: dict[str, Any], **config: Any) -> tuple[CoreServices, gw.MockGateway]:
    server = gw.MockGateway(embed_dim=32)
    url = await server.start()
    server.enqueue(*replies)
    data: dict[str, Any] = {"gateway": {"url": url, "autostart": False, "retries": 0, "backoff_s": 0.0, "timeout_s": 30.0}}
    data.update(config)
    return CoreServices.create(CoreConfig.from_dict(data, home=home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG)), server


async def ask(core: CoreServices, session: Any, root: Path, text: str) -> Any:
    return await core.loop.run(RunRequest(session_id=session.id, text=text, actor=OWNER, interface="cli", workspace_root=root))


def users(server: gw.MockGateway, index: int = -1) -> list[str]:
    """Сообщения человека в последнем (или выбранном) запросе модели — видимый агенту разговор."""
    return [message["content"] for message in server.requests[index]["messages"] if message.get("role") == "user"]


def texts(core: CoreServices, session_id: str) -> list[str]:
    return [turn.text for turn in core.conversation.turns(session_id)]


# --- откат ---------------------------------------------------------------------------------------------------------------


@async_test
async def test_rewind_drops_turns_from_the_context_and_never_from_the_journal(isolated_home, workdir):
    core, server = await make(isolated_home, gw.text("Ответ 1"), gw.text("Ответ 2"), gw.text("Ответ 3"), gw.text("Ответ заново"), gw.text("С чистого листа"))
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        for prompt in ("Раз", "Два", "Три"):
            await ask(core, session, workdir, prompt)
        first = core.conversation.turns(session.id)
        assert [turn.text for turn in first] == ["Раз", "Два", "Три"] and all(len(turn.runs) == 1 for turn in first) and first[0].last_seq < first[1].seq
        journal = len(core.events.list(session.id))
        for turns, actor, code in ((1, AGENT, "policy.human-only"), (4, OWNER, "conversation.range")):
            with pytest.raises(ConversationError) as error:
                core.conversation.rewind(session.id, turns, by=actor)
            assert error.value.code == code  # агент не переписывает свой контекст; ходов меньше, чем просят
        outcome = core.conversation.rewind(session.id, 2, by=OWNER)
        assert outcome["prompts"] == ["Два", "Три"] and outcome["cut_seq"] == first[0].last_seq and outcome["snapshot"] == "" and outcome["changed_files"] == []  # папка без git: снимков нет
        assert texts(core, session.id) == ["Раз"]
        events = core.events.list(session.id)
        assert len(events) == journal + 1 and events[-1].payload["kind"] == "rewound" and events[-1].payload["until_seq"] == outcome["cut_seq"] and any(event.payload.get("text") == "Три" for event in events)  # журнал только вырос (I-06)
        await ask(core, session, workdir, "Заново")
        assert users(server) == ["Раз", "Заново"] and texts(core, session.id) == ["Раз", "Заново"]
        deeper = core.conversation.rewind(session.id, 2, by=OWNER)  # откат за пределы первого: «Два» и «Три» остаются отменёнными
        assert deeper["prompts"] == ["Раз", "Заново"] and core.conversation.turns(session.id) == []
        await ask(core, session, workdir, "С чистого листа")
        assert users(server) == ["С чистого листа"]
        assert [record["action"] for record in core.audit.find(action="conversation.rewound")] == ["conversation.rewound"] * 2
    finally:
        await finish(core, server)


@async_test
async def test_rewind_lists_changed_files_and_the_human_decides_whether_to_restore_them(isolated_home, tmp_path):
    site = repo(tmp_path / "site")
    core, server = await make(isolated_home, gw.tool_calls(("fs_read", {"path": "a.txt"})), gw.tool_calls(("fs_write", {"path": "a.txt", "content": "изменено"})), gw.text("Записал"), gw.text("Ничего не делал"))
    try:
        session = core.sessions.create(cwd=str(site), interface="cli", title="Правки")
        await ask(core, session, site, "Поправь a.txt")
        assert (site / "a.txt").read_text(encoding="utf-8") == "изменено"
        await ask(core, session, site, "Ничего не делай")
        idle = core.conversation.rewind(session.id, by=OWNER)
        assert idle["changed_files"] == [] and idle["snapshot"]  # перед каждым ходом — снимок состояния файлов
        edit = core.conversation.rewind(session.id, by=OWNER)
        assert edit["changed_files"] == ["a.txt"] and edit["snapshot"] and edit["snapshot"] != idle["snapshot"]
        assert (site / "a.txt").read_text(encoding="utf-8") == "изменено"  # откат разговора файлы не трогает
        restored = await core.conversation.restore(session.id, edit["snapshot"], by=OWNER)
        assert restored["adapter"] == "git" and (site / "a.txt").read_text(encoding="utf-8") == "a\n" and core.events.list(session.id)[-1].payload["kind"] == "files_restored"
    finally:
        await finish(core, server)


@async_test
async def test_plain_folders_get_turn_snapshots_only_when_the_owner_opts_in(isolated_home, tmp_path):
    """Снапшоты на границах ходов (FR-SBX-009): в обычной папке — по выбору владельца."""
    folder = tmp_path / "notes"
    folder.mkdir()
    core, server = await make(isolated_home, gw.text("Хорошо"), context={"turn_snapshots": "always"})
    try:
        session = core.sessions.create(cwd=str(folder), interface="cli", title="Заметки")
        await ask(core, session, folder, "Привет")
        (folder / "n.txt").write_text("после хода", encoding="utf-8")
        outcome = core.conversation.rewind(session.id, by=OWNER)
        assert outcome["snapshot"]
        restored = await core.conversation.restore(session.id, outcome["snapshot"], by=OWNER)
        assert restored["adapter"] == "file" and not (folder / "n.txt").exists()  # возврат убирает и то, что появилось после снимка, — поэтому он не автоматический
    finally:
        await finish(core, server)


# --- повтор и ветка ------------------------------------------------------------------------------------------------------


@async_test
async def test_retry_reasks_the_last_prompt_and_a_branch_copies_the_live_history(isolated_home, workdir):
    core, server = await make(isolated_home, gw.text("Ответ 1"), gw.text("Ответ 2"), gw.text("Заново"), gw.text("Ответ ветки"))
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог", mode="plan")
        await ask(core, session, workdir, "Один")
        await ask(core, session, workdir, "Два")
        again = await core.conversation.retry(session.id, by=OWNER)
        assert again.text == "Заново" and users(server) == ["Один", "Два"] and texts(core, session.id) == ["Один", "Два"]  # «ответь заново»: тот же вопрос, новый ответ
        child = core.conversation.branch(session.id, 1, by=OWNER)
        assert child.meta["branched_from"] == {"session": session.id, "at_seq": core.conversation.turns(session.id)[0].last_seq, "turns": 1, "by": OWNER.to_dict()}
        assert child.title == "Ветка: Диалог" and child.mode == "plan" and child.cwd == session.cwd and texts(core, child.id) == ["Один"]
        await ask(core, child, workdir, "Ветка")
        assert users(server) == ["Один", "Ветка"] and "Ответ 1" in [message["content"] for message in server.requests[-1]["messages"] if message.get("role") == "assistant"]
        assert texts(core, session.id) == ["Один", "Два"]  # родитель не изменился
        assert core.conversation.branch(session.id, by=OWNER).meta["branched_from"]["turns"] == 0 and len(core.conversation.turns(child.id)) == 2
        with pytest.raises(ConversationError) as error:
            core.conversation.branch(session.id, 2, by=OWNER)
        assert error.value.code == "conversation.range"  # ветка без всей истории была бы пустой
    finally:
        await finish(core, server)
