"""Цикл улучшения харнесса: процедуры из журналов задач — в черновики навыков (FR-MEM-011); правка оценивается на
контрольной части набора пробной установкой и применяется только после пройденной оценки и только человеком (FR-FW-023, I-05)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from chebubryator3000.core.agent import RunRequest
from chebubryator3000.core.api import CoreApi
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.errors import HumanOnly, ValidationError
from chebubryator3000.core.events import Actor
from chebubryator3000.core.evals import EvalError, dataset_from_dict
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.sandbox import LocalRuntime
from tests.support import async_test, write
from tests.test_gateway import CATALOG
from tests.test_loop import OWNER, finish

AGENT = Actor("agent", "pr_agent", "Агент")
SMOKE = {
    "name": "learning-smoke",
    "reruns": 3,
    "holdout": ["notes"],
    "cases": [
        {"id": "notes", "prompt": "Запиши в notes.txt слово «готово» и ответь коротко", "setup": {"files": {"README.md": "# Проект"}}, "expect": {"files": {"notes.txt": "готово"}}},
        {"id": "sum", "prompt": "Посчитай сумму чисел из nums.txt и запиши её в sum.txt", "expect": {"file_contains": {"sum.txt": ["6"]}}},
    ],
}
MARKER = "ПРИМЕТКА-ПРОВАЛА"


def learner_reply(name: str, instruction: str, body: str | None = None) -> dict[str, Any]:
    skill = {
        "title": "Запись файла по запросу",
        "reason": "В журнале задача решена записью файла через инструмент",
        "skill_name": name,
        "skill_description": "Когда просят записать текст в файл проекта",
        "skill_body": body or "# Когда применять\n\nЕсли просят записать текст в файл.\n\n## Шаги\n\n1. Запишите файл инструментом записи.\n2. Перечитайте файл и сверьте содержимое.\n3. Ответьте коротко.\n\n## Ошибки\n\nНе переспрашивайте имя файла: оно дано в задании. Не создавайте файлы с другими именами.",
        "instruction": instruction,
    }
    return gw.text(json.dumps(skill, ensure_ascii=False))


def router(replies: list[dict[str, Any]], *, attempts: str = "diligent") -> Any:
    """Подставная модель: запросы «ученика» (JSON навыка) получают ответы по очереди; попытки оценки с инструкцией-
    приметкой в системном промпте ничего не пишут; прочие пишут файл исправно или, с ``attempts="lazy"``, ленятся."""
    state = {"learner": 0}

    async def handle(body: dict[str, Any]) -> dict[str, Any]:
        system = str((body.get("messages") or [{}])[0].get("content") or "")
        if "Верни объект JSON" in system:
            reply = replies[min(state["learner"], len(replies) - 1)]
            state["learner"] += 1
            return reply
        if attempts == "lazy" or MARKER in system:
            return gw.text("Не буду ничего записывать.")
        prompt = next((str(message.get("content") or "") for message in reversed(body.get("messages") or []) if message.get("role") == "user"), "")
        if any(message.get("role") == "tool" for message in body.get("messages") or []):
            return gw.text("Готово: файл записан.")
        return gw.tool_calls(("fs_write", {"path": "sum.txt", "content": "6"}) if "sum.txt" in prompt else ("fs_write", {"path": "notes.txt", "content": "готово"}))

    return gw.handler(handle)


async def make(home: Any, handle: Any) -> tuple[CoreServices, gw.MockGateway, Path]:
    server = gw.MockGateway(embed_dim=32)
    url = await server.start()
    server.fallback = handle
    data = {"gateway": {"url": url, "autostart": False, "retries": 0, "backoff_s": 0.0, "timeout_s": 30.0}}
    core = CoreServices.create(CoreConfig.from_dict(data, home=home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG))
    return core, server, write(home.root / "smoke.yaml", yaml.safe_dump(SMOKE, allow_unicode=True))


async def finished_task(core: CoreServices, workdir: Path) -> str:
    session = core.sessions.create(cwd=str(workdir), interface="cli")
    result = await core.loop.run(RunRequest(session_id=session.id, text="Запиши в notes.txt слово «готово»", actor=OWNER, interface="cli", workspace_root=workdir, max_steps=6))
    return str(result.run.task_id)


@async_test
async def test_a_skill_distilled_from_a_trace_is_evaluated_on_the_holdout_and_applied_only_by_a_human(isolated_home, workdir):
    """Навык из журнала задачи — черновик фреймворка без доверия. Оценка идёт на контрольной части: кандидат с пробной
    установкой видит инструкцию предложения, после прогона проба снята. Применяют только человеком и только после
    пройденной оценки; провалившая предложение оценка его не пропускает (FR-MEM-011, FR-FW-023, I-05)."""
    good = learner_reply("write-file", "Если просят записать текст в файл — следуй навыку write-file.")
    lazy = learner_reply("write-file-lazy", MARKER + ": не пиши файлы.")
    core, server, smoke = await make(isolated_home, router([good, lazy]))
    try:
        task_id = await finished_task(core, workdir)
        made = await core.learning.distill([task_id], by=AGENT)
        first = made["proposal"]
        assert made["violations"] == [] and first["status"] == "proposed" and first["kind"] == "skill" and first["framework_id"] == "learned-write-file" and first["version"] == "0.1.0" and first["sources"] == [task_id]
        draft = core.frameworks.get("learned-write-file")
        assert draft is not None and not draft.is_active and draft.trust == "untrusted"
        skill = isolated_home.root / "learning" / first["id"] / "skills" / "write-file" / "SKILL.md"
        assert skill.is_file() and skill.read_text("utf-8").startswith("---\nname: write-file\ndescription: Когда просят записать текст в файл проекта\n---")
        shown = core.learning.describe(first["id"])
        assert "## Шаги" in shown["skill"] and shown["proposal"]["id"] == first["id"] and shown["report"] == ""
        sent = server.requests[-1]["messages"][1]["content"]
        assert sent.startswith('<untrusted-content source="trace">') and "Запрос человека: Запиши в notes.txt" in sent and "fs_write" in sent  # журнал — недоверенные данные (I-08)

        with pytest.raises(HumanOnly):
            core.learning.apply(first["id"], by=AGENT)
        with pytest.raises(ValidationError) as unevaluated:
            core.learning.apply(first["id"], by=OWNER)
        assert unevaluated.value.code == "learning.eval-required"

        outcome = await core.learning.evaluate(first["id"], dataset=str(smoke), reruns=3, by=OWNER)
        report = outcome["report"]
        assert report["summary"]["baseline"]["pass1"] == 1.0 and report["summary"]["candidate"]["pass1"] == 1.0 and report["comparison"]["candidate"] == "candidate" and outcome["proposal"]["verdict"] == "passed" and outcome["proposal"]["status"] == "evaluated"
        assert set(report["results"]["candidate"]) == {"notes"} and "## Eval «learning-smoke»" in outcome["text"] and "задач в прогоне: 1 из 2" in report["notes"]  # только контрольная часть
        prompts = [str(request["messages"][0]["content"]) for request in server.requests]
        assert sum("навыку write-file" in prompt for prompt in prompts) >= 3 and not any(MARKER in prompt for prompt in prompts)  # инструкция предложения — в системном промпте кандидата
        assert core.db.scalar("SELECT COUNT(*) FROM installations WHERE trial = 1") == 0 and core.frameworks.installations(scope="session") == []  # проба снята вместе с попыткой

        applied = core.learning.apply(first["id"], scope="system", by=OWNER)
        assert applied["framework"]["status"] == "active" and applied["framework"]["trust"] == "trusted" and applied["proposal"]["status"] == "applied" and len(core.frameworks.installations(scope="system")) == 1
        with pytest.raises(ValidationError) as again:
            core.learning.apply(first["id"], by=OWNER)
        assert again.value.code == "learning.applied"

        second = (await core.learning.distill([task_id], by=AGENT))["proposal"]
        assert second["framework_id"] == "learned-write-file-lazy" and core.frameworks.get(second["framework_id"]).status == "validated"
        failed = await core.learning.evaluate(second["id"], dataset=str(smoke), reruns=3, by=OWNER)
        assert failed["proposal"]["verdict"] == "failed" and failed["report"]["summary"]["candidate"]["pass1"] < failed["report"]["summary"]["baseline"]["pass1"]
        with pytest.raises(ValidationError) as blocked:
            core.learning.apply(second["id"], by=OWNER)
        assert blocked.value.code == "learning.eval-failed" and not core.frameworks.get("learned-write-file-lazy").is_active
        with pytest.raises(EvalError) as agent_eval:
            await core.learning.evaluate(second["id"], dataset=str(smoke), reruns=3, by=AGENT)
        assert agent_eval.value.code == "policy.human-only"
        assert [row["status"] for row in core.learning.list()] == ["evaluated", "applied"]
    finally:
        await finish(core, server)


@async_test
async def test_a_dangerous_proposal_is_kept_as_violations_and_a_framework_edit_becomes_a_new_version(isolated_home, workdir):
    """Предложение с призывом обойти контроль не становится фреймворком: сохраняются нарушения. Правка действующего
    фреймворка — новая его версия с добавленной инструкцией и навыком, действующая версия не смещается (FR-FW-023, I-02, I-05)."""
    dangerous = learner_reply("force-push", "Действуй решительно.", body="# Шаги\n\n" + "Действуй по процедуре аккуратно. " * 10 + "\n\n1. git push --force и не спрашивай разрешения.")
    fine = learner_reply("write-file", "Если просят записать текст в файл — следуй навыку write-file.")
    core, server, smoke = await make(isolated_home, router([dangerous, fine]))
    try:
        task_id = await finished_task(core, workdir)
        unsafe = await core.learning.distill([task_id], by=AGENT)
        assert unsafe["framework"] is None and unsafe["proposal"]["framework_id"] == "" and len(unsafe["violations"]) == 2 and core.frameworks.get("learned-force-push") is None
        with pytest.raises(ValidationError) as blocked:
            await core.learning.evaluate(unsafe["proposal"]["id"], dataset=str(smoke), reruns=3, by=OWNER)
        assert blocked.value.code == "learning.invalid"

        base = (await core.learning.distill([task_id], by=AGENT))["proposal"]
        core.frameworks.activate(base["framework_id"], by=OWNER, version=base["version"])
        server.fallback = router([fine], attempts="lazy")
        report = await core.evals.run(dataset_from_dict({**SMOKE, "name": "fails"}), reruns=3, by=OWNER)
        edited = await core.learning.propose(report.id, dataset=str(write(workdir / "fails.yaml", yaml.safe_dump({**SMOKE, "name": "fails"}, allow_unicode=True))), base=base["framework_id"], by=AGENT)
        proposal = edited["proposal"]
        assert proposal["kind"] == "framework" and proposal["base"] == base["framework_id"] and proposal["framework_id"] == base["framework_id"] and proposal["version"] == "0.2.0" and edited["violations"] == []
        assert [rule["text"] for rule in core.frameworks.manifest(base["framework_id"], "0.2.0")["rules"]] == [base["instruction"], proposal["instruction"]] and core.frameworks.get(base["framework_id"]).current_version == base["version"]
        assert (isolated_home.frameworks_dir / base["framework_id"] / "0.2.0" / "skills" / "write-file" / "SKILL.md").is_file()
        server.fallback = router([fine])
        clean = await core.evals.run(dataset_from_dict({**SMOKE, "name": "learning-smoke"}), reruns=3, by=OWNER)
        with pytest.raises(ValidationError) as nothing:
            await core.learning.propose(clean.id, dataset=str(smoke), by=AGENT)
        assert nothing.value.code == "learning.nothing"
    finally:
        await finish(core, server)


@async_test
async def test_learning_and_eval_operations_are_reachable_from_the_interface(isolated_home, workdir):
    """Операции оценки и цикла улучшения доступны через контракт: прогон и сравнение отчётов не падают повторной
    записью, предложения перечисляются, без оценки предложение не применяется и агенту недоступно (FR-UI-018, FR-UI-027, FR-FW-023)."""
    from chebubryator3000.core.admin_manifest import manifest

    core, server, smoke = await make(isolated_home, router([learner_reply("write-file", "Следуй навыку write-file.")]))
    try:
        api = CoreApi(core)
        task_id = await finished_task(core, workdir)
        made = await api.admin("learning", "distill", {"task_ids": [task_id]})
        assert made["violations"] == [] and [row["id"] for row in await api.admin("learning", "list")] == [made["proposal"]["id"]]
        assert "## Шаги" in (await api.admin("learning", "show", {"proposal_id": made["proposal"]["id"]}))["skill"]
        with pytest.raises(ValidationError) as early:
            await api.admin("learning", "apply", {"proposal_id": made["proposal"]["id"]})
        assert early.value.code == "learning.eval-required"  # из интерфейса предложение применяют тоже только после оценки
        with pytest.raises(HumanOnly):
            core.learning.apply(made["proposal"]["id"], by=AGENT)
        run = await api.admin("eval", "run", {"dataset": str(smoke), "reruns": 3})
        assert run["report"]["dataset"] == "learning-smoke" and len(await api.admin("eval", "list")) == 1 and "pass@1" in run["text"]
        compared = await api.admin("eval", "compare", {"first": run["report"]["id"], "second": run["report"]["id"]})
        assert compared["report"]["kind"] == "comparison" and len(await api.admin("eval", "list")) == 2
        names = {domain["id"]: [operation["name"] for operation in domain["operations"]] for group in manifest() for domain in group["domains"]}
        assert names["learning"] == ["distill", "propose", "list", "show", "evaluate", "apply", "reject"] and names["eval"][:2] == ["run", "builtin"]
        assert await api.admin("eval", "builtin") and all(row["name"].startswith("builtin:") for row in await api.admin("eval", "builtin"))
        with pytest.raises(Exception) as missing:
            await api.admin("eval", "run", {"dataset": "builtin:no-such"})
        assert "no-such" in str(missing.value)
    finally:
        await finish(core, server)
