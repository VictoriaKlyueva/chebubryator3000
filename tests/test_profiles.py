"""Профили агентов (FR-ROLE-011, FR-EXT-004, FR-EXT-009), профили разрешений с наследованием (FR-ROLE-016), роли
фреймворка (FR-ROLE-003, FR-ROLE-004, FR-ROLE-005, FR-ROLE-006): профиль из папки, ограничения хода, потолки путей,
сети и инструментов, роли."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from chebubryator3000.core.agent import RunRequest
from chebubryator3000.core.errors import Chebubryator3000Error, HumanOnly
from chebubryator3000.core.events import Actor
from chebubryator3000.core.frameworks import validate
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.policy.engine import PolicyContext
from chebubryator3000.core.policy.model import PolicyRequest
from chebubryator3000.core.profiles import AgentProfile, PermissionProfile, ProfileError, ProfileService, apply_to_request, mode_ceiling, parse_profile
from chebubryator3000.core.risk import Effect
from chebubryator3000.core.tools.base import CallAspects
from tests.support import async_test, write
from tests.test_frameworks import activated, core_of, manifest_of
from tests.test_loop import OWNER, finish

AGENT = Actor("agent", "pr_main", "chebubryator3000")


def profile_of(folder: Path, body: str = "Ты редактор: только читай и отвечай кратко.\n", **settings: Any) -> AgentProfile:
    """Профиль из папки с одним PROFILE.md: настройки — в YAML-шапке, инструкции — в теле."""
    write(folder / "PROFILE.md", "---\n" + yaml.safe_dump(settings, allow_unicode=True, sort_keys=False) + "---\n" + body)
    return parse_profile(folder)


# --- разбор профиля и профиль разрешений ----------------------------------------------------------------------------


def test_profile_folder_parses_settings_instructions_and_rejects_mistakes(tmp_path: Path):
    folder = tmp_path / "profiles" / "reader"
    write(folder / "PROFILE.md", "---\ndescription: Только чтение\npermission_mode: plan\n---\nТы редактор.\n")
    write(folder / "profile.yaml", "description: Читатель\nmodel_alias: fast\ntools: [fs_read, glob]\nskills: [greeting]\nlimits: {max_steps: 12}\nmcp:\n  - {name: docs, transport: http, url: 'https://mcp.example.com'}\npermissions:\n  extends: base\n  paths:\n    read: ['docs/**']\n    deny: [locked*]\n  network:\n    allow: [example.com]\n")
    profile = parse_profile(folder)
    assert profile.name == "reader" and profile.description == "Читатель" and profile.instructions == "Ты редактор." and profile.source == "owner"  # profile.yaml важнее шапки
    assert profile.model_alias == "fast" and profile.tools == ["fs_read", "glob"] and profile.skills == ["greeting"] and profile.permission_mode == "plan"
    assert profile.limits == {"max_steps": 12.0} and profile.mcp == [{"name": "docs", "transport": "http", "url": "https://mcp.example.com"}]
    assert profile.permissions is not None and profile.permissions.read == ["docs/**"] and profile.permissions.deny == ["locked*"] and profile.permissions.extends == "base"
    assert profile_of(tmp_path / "plain").name == "plain" and profile_of(tmp_path / "plain").instructions.startswith("Ты редактор")  # только PROFILE.md
    with pytest.raises(ProfileError) as unknown:
        profile_of(tmp_path / "a", colour="red")
    assert unknown.value.details["errors"] == [{"field": "colour", "problem": "неизвестное поле"}]
    with pytest.raises(ProfileError) as mode:
        profile_of(tmp_path / "b", permission_mode="yolo")
    assert mode.value.details["errors"][0]["field"] == "permission_mode"
    with pytest.raises(ProfileError):
        profile_of(tmp_path / "c", limits={"steps": -1})
    with pytest.raises(ProfileError):
        parse_profile(tmp_path / "empty")  # ни profile.yaml, ни PROFILE.md


def test_permission_profile_inherits_and_only_narrows():
    base = PermissionProfile.from_dict({"paths": {"read": ["src/**", "docs/**"], "write": ["src/**"]}, "network": {"allow": ["example.com", "api.test.org"], "deny": ["tracker.com"]}})
    child = base.narrowed_by(PermissionProfile.from_dict({"paths": {"read": ["notes/**"], "deny": ["src/private*"]}, "network": {"allow": ["*.example.com"]}}))
    assert child.read == ["src/**", "docs/**", "notes/**"] and child.write == ["src/**"] and child.deny == ["src/private*"]
    assert child.network_allow == ["example.com"] and child.network_deny == ["tracker.com"]  # сеть — пересечение: наследник не расширяет
    untouched = base.narrowed_by(PermissionProfile())
    assert untouched.read == base.read and untouched.write == base.write and untouched.network_allow == base.network_allow  # без указаний наследуется целиком
    assert PermissionProfile().ceilings() == {}  # пустой профиль ничего не сужает
    ceilings = child.ceilings()
    assert ceilings["paths"] == {"read": child.read, "write": ["src/**"], "deny": ["src/private*"], "read_restricted": True, "write_restricted": True}
    assert ceilings["network_allow"] == ["example.com"] and ceilings["network_deny"] == ["tracker.com"]
    write_only = PermissionProfile.from_dict({"paths": {"write": []}}).ceilings()
    assert write_only["paths"]["read_restricted"] is False and write_only["paths"]["write_restricted"] is True  # писать нельзя ничего, читать — как сессия


def test_mode_ceiling_only_lowers_autonomy_and_request_is_narrowed():
    assert mode_ceiling("auto", None) == "auto" and mode_ceiling("auto", "plan") == "plan" and mode_ceiling("plan", "auto") == "plan" and mode_ceiling("default", "default") == "default"
    profile = AgentProfile(name="x", instructions="Будь краток", model_alias="fast", tools=["fs_read"], limits={"max_steps": 3})
    shaped = apply_to_request(profile, RunRequest(session_id="s", text="Привет"), session_mode="default")
    assert shaped.instructions == "Будь краток" and shaped.alias == "fast" and shaped.allowed_tools == ["fs_read"] and shaped.max_steps == 3 and shaped.text == "Привет"
    narrower = apply_to_request(profile, RunRequest(session_id="s", allowed_tools=["fs_read", "shell"], max_steps=1, alias="strong"), session_mode="default")
    assert narrower.allowed_tools == ["fs_read"] and narrower.max_steps == 1 and narrower.alias == "strong"  # явное в запросе важнее, пересечение — уже
    assert apply_to_request(None, RunRequest(session_id="s"), session_mode="default").allowed_tools is None


# --- ход с профилем: инструменты, режим, пути, навыки ----------------------------------------------------------------


@async_test
async def test_profile_shapes_the_run_and_its_policy(isolated_home, workdir):
    core, server = await core_of(isolated_home)
    try:
        profile_of(isolated_home.root / "profiles" / "reader", permission_mode="plan", tools=["fs_read", "fs_write", "skill"], skills=["greeting"], permissions={"paths": {"read": ["docs/**"], "deny": ["locked*"]}, "network": {"allow": ["example.com"]}})
        write(isolated_home.root / "skills" / "greeting" / "SKILL.md", "---\nname: greeting\ndescription: Как здороваться\n---\nПривет!\n")
        write(isolated_home.root / "skills" / "other" / "SKILL.md", "---\nname: other\ndescription: Другой навык\n---\nЧто-то\n")
        write(workdir / "docs" / "a.md", "текст документа\n")
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        server.enqueue(gw.tool_calls(("fs_read", {"path": "docs/a.md"}), ("fs_read", {"path": "locked.txt"}), ("fs_read", {"path": "other.txt"}), ("fs_write", {"path": "docs/b.md", "content": "x"}), ("skill", {"name": "other"}), ("shell", {"command": "echo hi"})), gw.text("Прочитал"))
        result = await core.loop.run(RunRequest(session_id=session.id, text="Посмотри документы", actor=OWNER, interface="cli", workspace_root=workdir, profile_name="reader"))
        assert result.ok and result.text == "Прочитал" and core.runs.get(result.run.id).profile == "reader"
        assert [t["function"]["name"] for t in server.requests[0]["tools"]] == ["fs_read", "fs_write", "skill"]  # инструменты профиля вместо всего набора
        system = server.requests[0]["messages"][0]["content"]
        assert "Ты редактор" in system and "- greeting:" in system and "- other:" not in system  # инструкции и навыки профиля
        results = [e.payload for e in core.events.list(session.id, types=("tool_result",))]
        assert sorted(r.get("code") or "ok" for r in results) == ["ceiling.tool", "ok", "plan.mode", "profile.path", "profile.path", "skill.profile"]  # shell вне профиля, запись — план, навык и пути закрыты
        assert any("закрыт профилем" in r["text"] for r in results) and any("вне путей" in r["text"] for r in results)  # запрет и чтение вне разрешённого
        assert not (workdir / "docs" / "b.md").exists() and result.run.meta["mode"] == "default"  # режим сессии не менялся — потолок только для этого хода
        permissions = PermissionProfile.from_dict({"paths": {"read": ["docs/**"]}, "network": {"allow": ["example.com"], "deny": ["tracker.com"]}})
        ctx = PolicyContext(session_id=session.id, workspace=workdir, ceilings=permissions.ceilings())

        def fetch(host: str) -> PolicyRequest:
            return PolicyRequest("web_fetch", {"url": f"https://{host}/x"}, CallAspects(domains=[host], effect=Effect.READ, risk_level=2), risk_class="external")

        assert core.policy.decide(fetch("api.example.com"), ctx).allowed
        assert core.policy.decide(fetch("tracker.com"), ctx).code == "profile.network" and core.policy.decide(fetch("evil.org"), ctx).code == "profile.network"
    finally:
        await finish(core, server)


@async_test
async def test_registered_profile_limits_steps_and_subagent_takes_a_profile(isolated_home, workdir):
    core, server = await core_of(isolated_home)
    try:
        service = core.profiles
        assert isinstance(service, ProfileService) and service.list() == []
        with pytest.raises(HumanOnly):
            service.register(AgentProfile(name="scout", limits={"max_steps": 1}), by=AGENT)  # профиль задаёт ограничения агента — только человек
        service.register(AgentProfile(name="scout", description="Разведчик", instructions="Ты разведчик", tools=["fs_read", "glob"], limits={"max_steps": 1}), by=OWNER)
        assert [profile.name for profile in service.list()] == ["scout"] and service.get("scout").instructions == "Ты разведчик" and service.get("scout").source == "owner"
        assert core.to_dict()["profiles"][0]["limits"] == {"max_steps": 1.0}
        session = core.sessions.create(cwd=str(workdir), interface="cli", title="Диалог")
        server.enqueue(gw.tool_calls(("glob", {"pattern": "*.py"})))
        result = await core.loop.run(RunRequest(session_id=session.id, text="Осмотрись", actor=OWNER, interface="cli", workspace_root=workdir, profile_name="scout"))
        assert not result.ok and result.stop_reason == "max_steps" and result.steps == 1  # лимит шагов профиля — стоп-правило хода
        parent = core.sessions.create(cwd=str(workdir), interface="cli", title="Родитель")
        core.profiles.register(AgentProfile(name="observer", instructions="Ты наблюдатель", tools=["fs_read", "glob"]), by=OWNER)
        server.enqueue(gw.tool_calls(("agent", {"task": "Найди файлы", "profile": "observer"})), gw.tool_calls(("fs_write", {"path": "x.txt", "content": "x"})), gw.text("Нашёл два файла"), gw.text("Готово"))
        result = await core.loop.run(RunRequest(session_id=parent.id, text="Поручи наблюдение", actor=OWNER, interface="cli", workspace_root=workdir))
        assert result.ok and result.text == "Готово" and not (workdir / "x.txt").exists()  # субагенту профиль не разрешает писать — даже если он попробует
        child = next(run for run in core.runs.list() if run.parent_run_id == result.run.id)
        assert child.profile == "observer" and child.status == "completed"
        assert [t["function"]["name"] for t in server.requests[-3]["tools"]] == ["fs_read", "glob"] and "Ты наблюдатель" in server.requests[-2]["messages"][0]["content"]
        assert [e.payload["code"] for e in core.events.list(child.session_id, types=("tool_result",))] == ["ceiling.tool"]
        service.remove("scout", by=OWNER)
        assert service.get("scout") is None
        with pytest.raises(Chebubryator3000Error):
            service.remove("scout", by=OWNER)
    finally:
        await finish(core, server)


@async_test
async def test_project_profiles_need_trust_and_framework_bundles_supply_profiles(isolated_home, workdir):
    core, server = await core_of(isolated_home)
    try:
        write(workdir / ".chebubryator3000" / "profiles" / "helper" / "profile.yaml", "description: Помощник проекта\ntools: [fs_read]\n")
        write(workdir / ".chebubryator3000" / "profiles" / "helper" / "PROFILE.md", "Ты помощник этого проекта.\n")
        project = core.projects.register(workdir, name="проект")
        assert core.profile_for("helper", core.sessions.create(cwd=str(workdir)), project) is None  # недоверенная папка (FR-ROLE-009)
        core.projects.set_trusted(project.id, True)
        project = core.projects.get(project.id)
        resolved = core.profile_for("helper", core.sessions.create(cwd=str(workdir)), project)
        assert resolved is not None and resolved.source == "project" and resolved.instructions == "Ты помощник этого проекта." and resolved.tools == ["fs_read"]
        bundle = isolated_home.root / "incoming" / "team"
        write(bundle / "framework.yaml", "id: team\nname: Команда\nversion: 1.0.0\nresources:\n  profiles: [reviewer]\n")
        write(bundle / "profiles" / "reviewer" / "PROFILE.md", "---\npermission_mode: plan\ntools: [fs_read]\n---\nТы ревьюер: читай и замечай.\n")
        core.frameworks.register(bundle, by=OWNER)
        assert core.frameworks.validate("team") == []
        session = core.sessions.create(cwd=str(workdir))
        core.frameworks.activate("team", by=OWNER)
        core.frameworks.install("team", scope="session", scope_ref=session.id, by=OWNER)
        reviewer = core.profile_for("reviewer", session, project)
        assert reviewer is not None and reviewer.source == "framework:team@1.0.0" and reviewer.permission_mode == "plan"  # профиль бандла важнее проектного и владельца
        assert core.profile_for("nobody", session, project) is None and core.profile_for(None, session, project) is None
    finally:
        await finish(core, server)


# --- роли фреймворка: загрузка, привязка, назначение, разделение обязанностей ----------------------------------------


@async_test
async def test_framework_roles_load_bind_and_separate_duties(isolated_home):
    core, server = await core_of(isolated_home)
    try:
        manifest = manifest_of(resources={"profiles": ["editor"]}, roles={"engineer": {"principal": "agent", "may": ["implement"], "task_kinds": ["feature"], "profile": "editor"}, "reviewer": {"principal": "human", "may": ["approve"], "separation_from": ["engineer"]}})
        assert validate(manifest) == []
        unknown = validate(manifest_of(roles={"engineer": {"principal": "agent", "profile": "nobody"}}))
        assert any(v.code == "reference" and v.path == "/roles/engineer/profile" for v in unknown)  # профиль роли должен быть в ресурсах
        project = core.projects.register(isolated_home.root / "alpha", name="альфа")
        activated(core.frameworks, manifest)
        assert [role.name for role in core.roles.for_project(project.id) if role.source.startswith("framework")] == []  # роли загружаются установкой
        core.frameworks.install("review-flow", scope="project", scope_ref=project.id, params={"reviewer": "Владелец"}, by=OWNER)
        roles = {role.name: role for role in core.roles.for_project(project.id)}
        assert set(roles) == {"engineer", "reviewer"} and roles["engineer"].source == "framework:review-flow" and roles["engineer"].profile == "editor"  # FR-ROLE-003
        worker = core.identity.create_agent("Исполнитель", key="worker")
        with pytest.raises(HumanOnly):
            core.roles.bind(project.id, worker, roles["reviewer"])  # роль требует человека
        core.roles.bind(project.id, worker, roles["engineer"])
        owner = core.identity.owner()
        core.roles.bind(project.id, owner, roles["reviewer"])
        assert [role.name for role in core.roles.roles_of(project.id, worker)] == ["engineer"] and [role.name for role in core.roles.roles_of(project.id, owner)] == ["reviewer"]
        assert core.roles.can_take(project.id, worker, "feature", step="implement") and not core.roles.can_take(project.id, worker, "feature", step="approve")  # FR-ROLE-005
        assert core.roles.independent_reviewer(project.id, worker, owner) and not core.roles.independent_reviewer(project.id, worker, worker)  # исполнитель не проверяет себя (FR-ROLE-006)
        stranger = core.identity.create_agent("Без роли", key="stranger")
        assert not core.roles.can_take(project.id, stranger, "feature", step="implement")  # субъект без привязки не получает прав роли (FR-ROLE-004)
    finally:
        await finish(core, server)
