"""Расширения (FR-EXT-006) и импорт (FR-FW-009, FR-EXT-010): сводка до установки, подтверждение человеком, вклад
установленного расширения в навыки, серверы, хуки и профили; источники — папка, архив, репозиторий; конвертер
определений другого харнесса."""

from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest

from chebubryator3000.core.compat import convert
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.errors import Chebubryator3000Error, HumanOnly
from chebubryator3000.core.events import Actor
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.sandbox import LocalRuntime
from chebubryator3000.core.sources import SourceError, redact_url
from chebubryator3000.core.tools.base import ToolContext
from tests.support import async_test, write
from tests.test_gateway import CATALOG
from tests.test_loop import OWNER
from tests.test_workspace import git

AGENT = Actor("agent", "pr_main", "chebubryator3000")
SERVER = Path(__file__).with_name("mcp_stdio_server.py")
HOOK = Path(__file__).with_name("hook_script.py")
PLUGIN = """name: docs-kit
version: 1.0.0
description: Заметки и документация
author: Владелец
mcp:
  - name: localdocs
    transport: stdio
    command: {python}
    args: [{server}]
    env: {{TEST_TOKEN: TEST_TOKEN}}
hooks:
  - {{on: task.awaiting_human, notify: [web]}}
"""
REPO_FRAMEWORK = """id: from-git
name: Из репозитория
version: 1.0.0
description: Только инструкции.
allowed_scopes: [session]
"""
FRAMEWORK = """id: tiny
name: Крошечный
version: 1.0.0
description: Только инструкции.
allowed_scopes: [session]
rules:
  - {kind: instruction, scope: session, text: "Отвечай кратко."}
"""


def plugin_folder(root: Path, *, manifest: str = PLUGIN) -> Path:
    write(root / "plugin.yaml", manifest.format(python=sys.executable, server=SERVER.as_posix()))
    write(root / "skills" / "release-notes" / "SKILL.md", "---\nname: release-notes\ndescription: Собрать заметки о релизе\n---\nСобери заметки.\n")
    write(root / "profiles" / "reviewer" / "PROFILE.md", "---\nname: reviewer\ndescription: Ревьюер расширения\ntools: [fs_read, grep]\n---\nТолько читай.\n")
    write(root / "hooks" / "hooks.json", json.dumps({"hooks": {"PreToolUse": [{"matcher": "fs_write", "hooks": [{"argv": [sys.executable, str(HOOK)]}]}]}}))
    write(root / "frameworks" / "tiny" / "framework.yaml", FRAMEWORK)
    return root


async def core_of(home: Any) -> CoreServices:
    return CoreServices.create(CoreConfig.from_dict({"gateway": {"url": "http://127.0.0.1:9", "autostart": False, "retries": 0}}, home=home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG))


def context(core: CoreServices, workdir: Path, session: Any) -> ToolContext:
    return ToolContext(run_id="", session_id=session.id, task_id=None, cwd=workdir, actor=AGENT, services=core, interface="cli")


# --- сводка и установка ---------------------------------------------------------------------------------------------------


@async_test
async def test_inspect_shows_everything_before_install_and_install_needs_a_human_confirmation(isolated_home, workdir, tmp_path):
    source = plugin_folder(tmp_path / "incoming" / "docs-kit")
    core = await core_of(isolated_home)
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        summary = core.plugins.inspect(source)
        assert summary["name"] == "docs-kit" and summary["version"] == "1.0.0" and summary["author"] == "Владелец"
        assert summary["skills"] == [{"name": "release-notes", "description": "Собрать заметки о релизе"}]
        assert summary["profiles"] == [{"name": "reviewer", "description": "Ревьюер расширения", "tools": ["fs_read", "grep"], "skills": [], "mcp": []}]
        assert summary["mcp"] == [{"name": "localdocs", "transport": "stdio", "source": "plugin", "ref": f"{sys.executable} {SERVER.as_posix()}", "secrets": ["TEST_TOKEN"]}]  # имена секретов видны, значения — не здесь
        assert [hook["event"] for hook in summary["hooks"]] == ["tool.pre", "task.awaiting_human"] and summary["hooks"][1]["action"] == "уведомление: web"
        assert summary["frameworks"][0]["id"] == "tiny" and summary["frameworks"][0]["allowed_scopes"] == ["session"] and summary["problems"] == []
        assert any(line.startswith("хук «tool.pre»") and HOOK.name in line for line in summary["commands"])  # команды — на виду до установки
        assert core.plugins.list() == [] and core.frameworks.get("tiny") is None and "release-notes" not in core.skills.names()  # просмотр ничего не регистрирует
        with pytest.raises(HumanOnly):
            core.plugins.install(source, by=AGENT, confirmed=True)  # агент не устанавливает расширения
        with pytest.raises(Chebubryator3000Error) as unconfirmed:
            core.plugins.install(source, by=OWNER)
        assert unconfirmed.value.code == "plugin.confirm" and unconfirmed.value.details["summary"]["name"] == "docs-kit" and core.plugins.list() == []
        plugin = core.plugins.install(source, by=OWNER, confirmed=True)
        assert plugin.enabled and plugin.installed_by == ("human", OWNER.id) and Path(plugin.path) == isolated_home.plugins_dir / "docs-kit" / "1.0.0" and (Path(plugin.path) / "skills").is_dir()
        assert plugin.frameworks == ["tiny"] and core.frameworks.get("tiny").status == "draft" and core.frameworks.effective(session.id) == []  # фреймворк расширения — черновик: не активен без подтверждения
        assert core.plugins.install(source, by=OWNER, confirmed=True).id == plugin.id  # та же версия с тем же содержимым — идемпотентно
        write(source / "skills" / "release-notes" / "SKILL.md", "---\nname: release-notes\ndescription: Другая\n---\nДругое.\n")
        with pytest.raises(Chebubryator3000Error) as clash:
            core.plugins.install(source, by=OWNER, confirmed=True)
        assert clash.value.code == "plugin.version-exists"
        broken = write(tmp_path / "broken" / "plugin.yaml", "name: Bad_Name\n")
        with pytest.raises(Chebubryator3000Error) as invalid:
            core.plugins.inspect(broken.parent)
        assert invalid.value.code == "plugin.invalid" and "version" in invalid.value.details["violations"][0]["message"] and invalid.value.details["violations"][1]["path"] == "/name"
        with pytest.raises(Chebubryator3000Error) as missing:
            core.plugins.inspect(tmp_path / "nowhere")
        assert missing.value.code == "plugin.not-found"
    finally:
        await core.close()


@async_test
async def test_installed_plugin_contributes_skills_servers_hooks_and_profiles_until_disabled_or_removed(isolated_home, workdir, tmp_path):
    core = await core_of(isolated_home)
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        ctx = context(core, workdir, session)
        plugin = core.plugins.install(plugin_folder(tmp_path / "incoming" / "docs-kit"), by=OWNER, confirmed=True)
        assert "release-notes" in core.skills_index(session, workdir, trusted=False) and core.skills.get("release-notes").scope == "plugin"  # навык расширения — в индексе владельца
        assert [(spec.name, spec.source) for spec in core.mcp.specs(session.id)] == [("localdocs", "plugin:docs-kit")]
        assert "localdocs__echo" in [tool.name for tool in await core.mcp.prepare(session.id, root=workdir)]  # сервер расширения подключается как любой другой
        hooks = core.hooks.definitions(session.id)
        assert sorted((hook.source, hook.event, hook.notify) for hook in hooks) == [("plugin:docs-kit", "task.awaiting_human", ["web"]), ("plugin:docs-kit", "tool.pre", [])]
        verdict = await core.hooks.run("tool.pre", {"tool": "fs_write", "args": {"path": "src/a.py"}}, ctx)
        assert verdict.blocked and "Запись в src запрещена хуком" in verdict.reason  # хук расширения исполняется в песочнице
        reviewer = core.profile_for("reviewer", session)
        assert reviewer.tools == ["fs_read", "grep"] and reviewer.source == "plugin:docs-kit" and reviewer.instructions == "Только читай."
        assert [row["action"] for row in core.db.query("SELECT action FROM audit WHERE object = 'docs-kit' ORDER BY seq")] == ["plugin.installed"]
        with pytest.raises(HumanOnly):
            core.plugins.set_enabled("docs-kit", False, by=AGENT)
        core.plugins.set_enabled("docs-kit", False, by=OWNER)
        assert "release-notes" not in core.skills_index(session, workdir, trusted=False) and core.mcp.specs(session.id) == [] and core.hooks.definitions(session.id) == [] and core.profile_for("reviewer", session) is None  # отключён — ничего не вносит
        core.plugins.set_enabled("docs-kit", True, by=OWNER)
        assert "release-notes" in core.skills_index(session, workdir, trusted=False)
        core.plugins.uninstall("docs-kit", by=OWNER)
        assert core.plugins.list() == [] and not Path(plugin.path).exists() and core.frameworks.get("tiny") is not None  # фреймворк остаётся в реестре — его удаляют отдельно
        with pytest.raises(Chebubryator3000Error) as again:
            core.plugins.uninstall("docs-kit", by=OWNER)
        assert again.value.code == "plugin.not-found"
    finally:
        await core.close()


# --- источники: архив и репозиторий ----------------------------------------------------------------------------------------


@async_test
async def test_plugin_and_framework_arrive_from_an_archive_or_a_repository(isolated_home, tmp_path):
    core = await core_of(isolated_home)
    try:
        source = plugin_folder(tmp_path / "incoming" / "docs-kit")
        packed = tmp_path / "incoming" / "docs-kit.zip"
        with zipfile.ZipFile(packed, "w") as zipped:  # архив с обёрткой «папка в папке»
            for file in sorted(source.rglob("*")):
                if file.is_file():
                    zipped.write(file, f"wrapper/docs-kit/{file.relative_to(source).as_posix()}")
        assert core.plugins.inspect(packed)["name"] == "docs-kit" and core.plugins.install(packed, by=OWNER, confirmed=True).version == "1.0.0"
        assert [plugin.name for plugin in core.plugins.list()] == ["docs-kit"] and (Path(core.plugins.get("docs-kit").path) / "skills" / "release-notes" / "SKILL.md").is_file()

        repo = tmp_path / "fw-repo"
        repo.mkdir()
        git(repo, "init", "-q")
        write(repo / "framework.yaml", REPO_FRAMEWORK)
        write(repo / "FRAMEWORK.md", "# Из репозитория\nОтвечай кратко.\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "from-git")
        framework = core.frameworks.register(repo.as_uri(), by=OWNER)  # репозиторий по адресу file:// — клонируется и копируется в хранилище владельца
        assert framework.id == "from-git" and framework.status == "draft" and Path(framework.path) == isolated_home.frameworks_dir / "from-git" / "1.0.0" and not (Path(framework.path) / ".git").exists() and (Path(framework.path) / "FRAMEWORK.md").is_file()
        assert core.frameworks.register(repo.as_uri(), by=OWNER).current_version == "1.0.0"  # повторный импорт — та же версия, без конфликта
        with pytest.raises(SourceError) as absent:
            core.frameworks.register((tmp_path / "no-such-repo.git").as_uri(), by=OWNER)
        assert absent.value.code == "source.clone" and "no-such-repo" in str(absent.value)
        assert redact_url("https://user:secret-token@example.com/a.git") == "https://***@example.com/a.git"
    finally:
        await core.close()


# --- конвертер определений другого харнесса ------------------------------------------------------------------------------


@async_test
async def test_definitions_of_another_harness_become_a_plugin(isolated_home, workdir, tmp_path):
    """Определения другого харнесса (.claude/agents, .agents/skills) становятся плагином «chebubryator3000» (FR-EXT-006, FR-EXT-013)."""
    other = tmp_path / "other-project"
    write(other / ".claude" / "agents" / "reviewer.md", "---\nname: Code Reviewer\ndescription: Ревьюирует код\nmodel: sonnet\ntools: Read, Grep, TodoWrite\n---\nПроверяй код на ошибки.\n")
    write(other / ".cursor" / "agents" / "scout.md", "---\nname: scout\ndescription: Разведчик\ntools: [WebSearch, Mcp__weird__thing]\n---\nИщи в сети.\n")
    write(other / ".claude" / "agents" / "broken.md", "---\nname: '!!!'\ndescription: Имя не приводится к допустимому\n---\n…\n")
    write(other / ".agents" / "skills" / "greeting" / "SKILL.md", "---\nname: greeting\ndescription: Как здороваться\n---\nПривет!\n")
    write(other / ".claude" / "skills" / "greeting" / "SKILL.md", "---\nname: greeting\ndescription: Дубль\n---\nДубль.\n")
    write(other / ".cursor" / "rules" / "python.mdc", "---\ndescription: Стиль Python\nglobs: [\"**/*.py\"]\nalwaysApply: false\n---\nИспользуй type hints.\n")
    write(other / ".claude" / "settings.json", json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "python $CLAUDE_PROJECT_DIR/hooks/lint.py", "timeout": 20}, {"type": "prompt", "prompt": "проверь"}]}]}}))
    report = convert(other, tmp_path / "plugin", name="from-other")
    assert report["skills"] == ["greeting"] and report["profiles"] == ["code-reviewer", "scout"] and report["rules"] == ["Стиль Python"]
    assert report["hooks"] == ["PreToolUse: python ./hooks/lint.py"]
    assert {item["what"] for item in report["skipped"]} == {"навык .claude/skills/greeting", "агент .claude/agents/broken.md", "инструменты агента scout", "хук PreToolUse"}
    core = await core_of(isolated_home)
    try:
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        plugin = core.plugins.install(tmp_path / "plugin", by=OWNER, confirmed=True)
        assert plugin.name == "from-other" and "2 агентов, 1 навыков, 1 правил, 1 хуков" in plugin.description
        reviewer = core.profile_for("code-reviewer", session)
        assert sorted(reviewer.tools) == ["fs_read", "grep", "plan"] and reviewer.model_alias is None and reviewer.instructions == "Проверяй код на ошибки."  # модель другого харнесса не переносится
        assert core.profile_for("scout", session).tools == ["web_search"] and "greeting" in core.skills_index(session, workdir, trusted=False) and core.skills.get("greeting").scope == "plugin"
        assert [(hook.event, hook.matcher, hook.command, hook.timeout_s) for hook in core.hooks.definitions(session.id)] == [("tool.pre", "shell", "python ./hooks/lint.py", 20.0)]
        assert core.frameworks.get("imported-rules").status == "draft" and core.frameworks.validate("imported-rules") == [] and core.frameworks.get("imported-rules").status == "validated" and core.frameworks.effective(session.id) == []  # правила — фреймворком: проверен, но не активен без подтверждения
    finally:
        await core.close()


def test_convert_refuses_bad_names_and_a_non_empty_target(tmp_path):
    write(tmp_path / "src" / ".claude" / "rules" / "a.md", "Правило.\n")
    with pytest.raises(Chebubryator3000Error):
        convert(tmp_path / "src", tmp_path / "out", name="Bad Name")
    write(tmp_path / "out" / "occupied.txt", "x")
    with pytest.raises(Chebubryator3000Error) as error:
        convert(tmp_path / "src", tmp_path / "out", name="good-name")
    assert error.value.code == "compat.target-exists"
    with pytest.raises(Chebubryator3000Error):
        convert(tmp_path / "missing", tmp_path / "out2", name="good-name")
