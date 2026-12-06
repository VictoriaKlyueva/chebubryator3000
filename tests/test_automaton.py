"""Эталонный диалоговый автомат (FR-UI-011): детерминированные реплики из таблицы, без модели и инструментов,
режим L0; таблица владельца проверяется кодом; необязательный шаг модели показывает только прошедшее проверку."""

from __future__ import annotations

from pathlib import Path

import pytest

from chebubryator3000.core.agent import RunRequest
from chebubryator3000.core.automaton import DEFAULT, PREFIX, STOP_PHRASE, check_reply, load_automaton
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.errors import ConfigError, HumanOnly
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.identity import Principal
from chebubryator3000.core.policy.model import MODE_AUTOMATON, MODE_DEFAULT
from chebubryator3000.core.sandbox import LocalRuntime
from tests.support import async_test, write
from tests.test_gateway import CATALOG
from tests.test_loop import OWNER, finish

OWNER_PRINCIPAL = Principal("pr_owner", "human", "Владелец", True)
AGENT_PRINCIPAL = Principal("pr_agent", "agent", "Агент")
HELLO = "Chebubryator3000. Здравствуйте. Чем помочь?"


async def core_of(home, url: str = "http://127.0.0.1:9/") -> CoreServices:
    data = {"gateway": {"url": url, "autostart": False, "retries": 0, "backoff_s": 0.0, "timeout_s": 5.0}}
    return CoreServices.create(CoreConfig.from_dict(data, home=home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG))


def points(core: CoreServices, session_id: str) -> list[dict]:
    return [event.payload for event in core.events.list(session_id, types=("decision",)) if event.payload.get("kind") in ("tools", "point")]


# --- таблица и проверка реплики ------------------------------------------------------------------------------------------


def test_check_table_gives_the_expected_answer_and_the_reply_breaks_no_rules():
    table = load_automaton(None)
    rows = table.table()
    assert [row["expected"] for row in rows][:2] == ["Chebubryator3000. Здравствуйте. Я вас слушаю: скажите, что нужно.", HELLO] and len(rows) == 14
    for row in rows:
        reply = table.answer(row["input"])
        assert reply == row["expected"] and reply.startswith(PREFIX) and check_reply(reply, table.stop) is None  # детерминированность; реплика — не код, план, требование и не цитата
    assert table.answer("  ПРИВЕТ, это я! ") == table.answer("привет") and table.answer("Составь, пожалуйста, план по шагам") == table.answer("план")
    assert table.answer("Остановись, пожалуйста") == STOP_PHRASE and table.is_stop(table.answer("СТОП"))
    assert table.answer("народ") != table.answer("код") and table.answer("хочу код") == table.answer("код")  # слово целиком, а не подстрока
    assert not table.model and table.source == ""  # по умолчанию — только код, без шага модели


@pytest.mark.parametrize(
    ("reply", "problem"),
    [
        ("Привет", "должна начинаться"),
        ("Chebubryator3000. Вот решение:\n```python\nprint(1)\n```", "похоже на код"),
        ("Chebubryator3000. План:\n1. Сделать\n2. Проверить", "похоже на план"),
        ("Chebubryator3000. Этапы работ расписаны", "упоминание плана"),
        ("Chebubryator3000. Требования: отвечать быстро", "похоже на требование"),
        ('Chebubryator3000. Он сказал: «привет»', "кавычки"),
        ("Chebubryator3000. " + "очень длинный ответ " * 40, "длиннее"),
    ],
)
def test_check_reply_names_what_is_forbidden(reply: str, problem: str):
    assert problem in (check_reply(reply) or "")


def test_check_reply_rejects_verbatim_echo_of_a_long_message():
    echo = "Пожалуйста, объясни мне, как устроена сборка этого проекта и что нужно сделать перед запуском тестов"
    assert check_reply(f"Chebubryator3000. {echo}") is None and check_reply(f"Chebubryator3000. {echo}", original=echo) is not None  # без сообщения человека нечем уличить в цитате
    assert check_reply("Chebubryator3000. Понял вас: объясню.", original=echo) is None and check_reply(STOP_PHRASE) is None


def test_owner_table_adds_rules_first_and_invalid_replies_never_load(tmp_path: Path):
    path = tmp_path / "automaton.yaml"
    write(path, "rules:\n  - keywords: [погода]\n    reply: Chebubryator3000. В эталонном режиме о погоде не знаю.\n  - keywords: [джава]\n    reply: Chebubryator3000. Джава — не здесь.\nfallback: Chebubryator3000. Не понимаю, повторите иначе.\n")
    table = load_automaton(path)
    assert table.source == str(path) and table.rules[0].keywords == ("погода",) and table.answer("Как погода?") == "Chebubryator3000. В эталонном режиме о погоде не знаю."
    assert table.answer("Привет") == HELLO and table.answer("Что-то непонятное zzz") == "Chebubryator3000. Не понимаю, повторите иначе."  # встроенные правила остались после правил владельца
    for broken in ("rules:\n  - keywords: [x]\n    reply: Привет\n", "rules:\n  - keywords: [x]\n    reply: |\n      Chebubryator3000. Вот:\n      ```\n      print(1)\n      ```\n", "rules: не список\n", "stop: Пока\n"):
        write(path, broken)
        with pytest.raises(ConfigError):
            load_automaton(path)
    assert load_automaton(tmp_path / "нет-файла") is DEFAULT


# --- режим сессии «автомат» ---------------------------------------------------------------------------------------------


@async_test
async def test_reference_automaton_answers_from_the_table_without_model_or_tools(isolated_home, workdir):
    core = await core_of(isolated_home)  # шлюз недоступен: автомату модель не нужна
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Автомат", mode=MODE_AUTOMATON)
        for row in DEFAULT.table():
            result = await core.loop.run(RunRequest(session_id=session.id, text=row["input"], actor=OWNER, interface="cli", workspace_root=workdir))
            assert result.ok and result.text == row["expected"] and result.steps == 1 and result.run.meta["agency"]["level"] == "L0"  # L0: все точки решил код
        assert result.usage.get("model_calls", 0) == 0 and result.usage.get("cost", 0.0) == 0.0
        types = {event.type for event in core.events.list(session.id)}
        assert "tool_call" not in types and "approval" not in types and "question" not in types
        assert [(point["point"], point["decider"]) for point in points(core, session.id)[:2]] == [("D4", "code"), ("D1", "code")] and points(core, session.id)[0]["count"] == 0  # инструменты не предлагались, ответ дало код
        assert all(event.payload.get("decider") == "code" for event in core.events.list(session.id, types=("decision",)))
        assert core.sessions.set_mode(session.id, MODE_DEFAULT, by=OWNER_PRINCIPAL).mode == MODE_DEFAULT  # из автомата в обычный режим — только человек
        core.sessions.set_mode(session.id, MODE_AUTOMATON, by=AGENT_PRINCIPAL)  # понизить агент может
        with pytest.raises(HumanOnly):
            core.sessions.set_mode(session.id, MODE_DEFAULT, by=AGENT_PRINCIPAL)
    finally:
        await core.close()


@async_test
async def test_builtin_reference_automaton_framework_switches_the_session_to_the_table(isolated_home, workdir):
    server = gw.MockGateway(embed_dim=32)
    url = await server.start()
    core = await core_of(isolated_home, url)
    try:
        registry = core.frameworks
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="С фреймворком")
        registry.install("reference-automaton", scope="session", scope_ref=session.id, by=OWNER)
        registry.refresh(session.id)
        assert core.effective_mode(session) == MODE_AUTOMATON and session.mode == MODE_DEFAULT  # потолок фреймворка: без правок и инструментов, режим сессии не менялся
        result = await core.loop.run(RunRequest(session_id=session.id, text="Привет", actor=OWNER, interface="cli", workspace_root=workdir))
        assert result.ok and result.text == HELLO and server.requests == []  # модель не спрашивали
    finally:
        await finish(core, server)


@async_test
async def test_model_step_is_shown_only_after_the_code_check(isolated_home, workdir):
    write(isolated_home.root / "automaton.yaml", "model: fast\n")
    server = gw.MockGateway(embed_dim=32)
    url = await server.start()
    core = await core_of(isolated_home, url)
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Автомат с моделью", mode=MODE_AUTOMATON)
        server.enqueue(gw.text("Chebubryator3000. Вот код:\n```python\nprint(1)\n```"), gw.text("Chebubryator3000. Рад вас видеть. Чем помочь?"))
        rejected = await core.loop.run(RunRequest(session_id=session.id, text="Привет", actor=OWNER, interface="cli", workspace_root=workdir))
        assert rejected.ok and rejected.text == HELLO and rejected.usage["model_calls"] == 1 and rejected.run.meta["agency"]["level"] == "L1"  # код не прошёл проверку — реплика таблицы; уровень фактический — L1
        assert any("не прошёл проверку" in event.payload["text"] for event in core.events.list(session.id, types=("message",))) and "tools" not in server.requests[0]  # инструменты не предлагались
        assert points(core, session.id)[1]["validated"] is False and "похоже на код" in points(core, session.id)[1]["problem"]
        accepted = await core.loop.run(RunRequest(session_id=session.id, text="Как дела?", actor=OWNER, interface="cli", workspace_root=workdir))
        assert accepted.ok and accepted.text == "Chebubryator3000. Рад вас видеть. Чем помочь?" and server.requests[1]["model"] == "fast" and points(core, session.id)[3]["validated"] is True
        server.fail_with.append((500, "шлюз лёг"))
        crashed = await core.loop.run(RunRequest(session_id=session.id, text="Спасибо", actor=OWNER, interface="cli", workspace_root=workdir))
        assert crashed.ok and crashed.text == DEFAULT.answer("спасибо")  # ошибка шлюза не ломает автомат
    finally:
        await finish(core, server)
