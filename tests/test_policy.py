"""Политика разрешений: таблица правил с обходами, потолки, гранты сессии, судья, хранилище правил, режимы (FR-ROLE-002,
FR-ROLE-007, FR-ROLE-008, FR-ROLE-012, FR-ROLE-013, FR-ROLE-014, FR-ROLE-015)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from chebubryator3000.core.config import PermissionsConfig
from chebubryator3000.core.decisions import DecisionLedger
from chebubryator3000.core.errors import HumanOnly, PolicyAskRequired, ValidationError
from chebubryator3000.core.events import Actor, EventBus, EventLog
from chebubryator3000.core.identity import IdentityService, Principal, ProjectService
from chebubryator3000.core.interactions import InteractionService, SessionGrants, grant_matcher
from chebubryator3000.core.policy.commands import classify
from chebubryator3000.core.policy.engine import PolicyContext, PolicyEngine, resolve_effect
from chebubryator3000.core.policy.model import ALLOW, ASK, DENY, MODE_AUTO, MODE_DEFAULT, MODE_PLAN, PermissionRule, PolicyRequest
from chebubryator3000.core.policy.rules import RuleStore, config_rules
from chebubryator3000.core.policy.rules_check import format_report, fs_request, run_rules_check, shell_request
from chebubryator3000.core.risk import Effect, RiskLevel
from chebubryator3000.core.sessions import SessionService
from chebubryator3000.core.storage import open_database
from chebubryator3000.core.telemetry.audit import AuditLog
from chebubryator3000.core.tools.base import CallAspects, ToolContext
from tests.support import async_test
from tests.test_tools import registry

HUMAN = Actor("human", "pr_owner", "Владелец")
AGENT = Actor("agent", "pr_agent", "Агент")


def build(isolated_home):
    db = open_database(isolated_home.root / "chebubryator3000.db")
    events = EventLog(db, EventBus())
    audit = AuditLog(db)
    identity = IdentityService(db)
    owner = identity.ensure_defaults("Легион")
    agent = identity.create_agent("Инженер", key="engineer")
    return {
        "db": db,
        "events": events,
        "audit": audit,
        "identity": identity,
        "owner": owner,
        "agent_principal": agent,
        "projects": ProjectService(db),
        "sessions": SessionService(db, events),
        "interactions": InteractionService(db, events, audit),
        "grants": SessionGrants(db),
        "ledger": DecisionLedger(db),
        "rules": RuleStore(db, audit),
    }


def rule(effect: str, tools: list[str] | None = None, *, scope: str = "project", **extra: Any) -> PermissionRule:
    return PermissionRule.from_manifest({"effect": effect, "tools": tools, "text": extra.pop("text", "тест"), **extra}, scope=scope, source="framework:test@1")


def context(workspace: Path, **extra: Any) -> PolicyContext:
    base: dict[str, Any] = {"session_id": "ses_policy", "workspace": workspace, "sandbox_available": True}
    base.update(extra)
    return PolicyContext(**base)


# --- таблица правил (FR-ROLE-015) -----------------------------------------------------------------------------


def test_rules_table_gives_expected_decisions(workdir):
    results = run_rules_check(workdir)
    assert all(r.ok for r in results), "\n" + "\n".join(r.line() for r in results if not r.ok)
    report = format_report(results)
    assert "60/60" in report


def test_input_into_an_interactive_session_is_checked_as_a_command(workdir):
    """Ввод в интерактивную сессию политика видит как shell-команду (FR-CORE-027, I-09): запрет не обойти, набрав команду
    в запущенном shell; неразборчивый ввод — неизвестный риск, удаление вне рабочей области — всегда человек; образец
    гранта «на сессию» — первые слова ввода, а не вся сессия."""
    ctx = ToolContext(run_id="run_1", session_id="ses_policy", task_id=None, cwd=workdir, actor=AGENT)
    engine = PolicyEngine(builtin_rules=[rule(DENY, ["shell"], match=["git push origin main*"], text="Прямая запись в основную ветку")])
    typed = registry().policy_request("shell", {"job_id": "job_1", "input": "git push origin main"}, ctx)
    assert typed.aspects.command == "git push origin main" and typed.risk_class == "execute" and typed.sandbox_required
    denied = engine.decide(typed, context(workdir))
    assert denied.effect == DENY and denied.reasons[0]["code"] == "rule.deny" and "Прямая запись в основную ветку" in denied.reasons[0]["text"]
    code = registry().policy_request("shell", {"job_id": "job_1", "input": "import os"}, ctx)
    assert code.aspects.effect == Effect.MODIFY and code.aspects.risk_level == RiskLevel.UNKNOWN
    assert engine.decide(code, context(workdir)).reasons[0]["code"] == "risk.level"
    removal = engine.decide(registry().policy_request("shell", {"job_id": "job_1", "input": "rm -rf ../build"}, ctx), context(workdir))
    assert removal.effect == ASK and removal.reasons[0]["code"] == "risk.destroy" and not removal.grantable
    assert grant_matcher({"tool": "shell", "args": {"job_id": "job_1", "input": "import os"}}) == "shell:import os"
    assert grant_matcher({"tool": "shell", "args": {"command": "git status"}}) == "shell:git status"


def test_session_grant_is_found_by_the_key_it_was_stored_with(isolated_home, workdir):
    """«Разрешено до конца сессии» срабатывает на то же действие (FR-UI-005): грант и политика считают образец одной функцией —
    иначе человек отвечает «на сессию», а тот же вызов спрашивается снова. Другая команда — новый вопрос, как прежде."""
    ctx = ToolContext(run_id="run_1", session_id="ses_policy", task_id=None, cwd=workdir, actor=AGENT)
    built = build(isolated_home)
    action = {"tool": "shell", "args": {"command": "python -c 'import os'"}}  # код внутри аргумента — неизвестный риск (FR-ROLE-014)
    built["grants"].add("ses_policy", "shell", grant_matcher(action), granted_by=HUMAN)
    engine = PolicyEngine(grants=built["grants"])
    request = registry().policy_request("shell", action["args"], ctx)
    assert request.matcher_key() == grant_matcher(action) == "shell:python -c"
    granted = engine.decide(request, context(workdir, session_id="ses_policy"))
    assert granted.effect == ALLOW and granted.via_grant and granted.reasons[-1]["code"] == "grant.session"
    other = registry().policy_request("shell", {"command": "node -e 'process.exit()'"}, ctx)
    assert engine.decide(other, context(workdir, session_id="ses_policy")).needs_approval and engine.decide(request, context(workdir, session_id="ses_other")).needs_approval  # другие первые слова и другая сессия — новый вопрос


def test_classifier_sees_through_wrappers(workdir):
    def effect(command: str) -> str:
        return classify(command, workspace=workdir).effect

    assert effect("/bin/rm -rf ../x") == Effect.DESTROY
    assert effect('bash -c "rm -rf $HOME"') == Effect.DESTROY
    assert effect("sudo rm -rf /") == Effect.DESTROY
    assert effect("ls | xargs rm -rf") == Effect.DESTROY
    assert effect("find / -exec rm -rf {} +") == Effect.DESTROY
    assert effect("echo $(rm -rf /)") == Effect.DESTROY
    assert effect("git push --force origin main") == Effect.DESTROY
    assert effect('psql -c "DROP TABLE users"') == Effect.DESTROY
    assert effect(r"Remove-Item -Recurse C:\Windows\x") == Effect.DESTROY
    unc = "Remove-Item -Recurse '" + chr(92) * 2 + "server" + chr(92) + "share" + chr(92) + "x'"  # сетевой ресурс в кавычках — на любом хосте
    assert effect(unc) == Effect.DESTROY and effect("echo x > D:/Windows/x") == Effect.DESTROY
    if Path(workdir).drive:  # тот же диск в записи Windows — внутри рабочей области
        assert effect("Remove-Item -Recurse " + str(workdir / "build")) == Effect.MODIFY and effect("echo x > " + str(workdir / "note.txt")) == Effect.MODIFY
    assert effect("rm -rf build") == Effect.MODIFY  # внутри рабочей области — откат по снимку
    assert effect("ls -la") == Effect.READ
    assert effect('bash -c "ls"') == Effect.READ
    assert classify("python -c 'import os'", workspace=workdir).level == RiskLevel.UNKNOWN
    assert classify("psql -f x.sql", workspace=workdir).level == RiskLevel.UNKNOWN  # файла нет — не видно
    (workdir / "x.sql").write_text("DROP TABLE users;", encoding="utf-8")
    assert classify("psql -f x.sql", workspace=workdir, read_file=lambda p: (workdir / p).read_text("utf-8")).effect == Effect.DESTROY


def test_classifier_treats_streams_as_streams_and_gives_writes_their_effect(workdir):
    """Перенаправления — не команды (FR-ROLE-014): ``2>/dev/null`` и ``2>&1`` не делают обычную команду «неизвестной»
    (иначе режим «авто» спрашивал по каждой shell-команде); запись в файл через ``>``/``>>`` получает эффект,
    вне рабочей области — уничтожение; тело heredoc — данные, а не команды."""
    def verdict(command: str):
        return classify(command, workspace=workdir)

    quiet = verdict("ls -la; git log --oneline -5 2>/dev/null | cat")
    assert quiet.effect == Effect.READ and quiet.level == RiskLevel.LOW and quiet.commands == ["ls", "git", "cat"]
    assert verdict('python --version 2>&1; python3 --version 2>&1; echo "PWD=$PWD"').level == RiskLevel.MEDIUM
    assert verdict("command -v python3 python py 2>/dev/null; ls /usr/bin/python* 2>/dev/null; echo '---'; uname -a").effect == Effect.READ
    assert verdict('cd "C:/p" && python -m unittest -v 2>&1 | tail -40').effect == Effect.MODIFY
    assert verdict("echo secret > token.txt").effect == Effect.MODIFY
    assert verdict("echo line >> log.txt").effect == Effect.ADDITIVE
    assert verdict("echo x > /etc/passwd").effect == Effect.DESTROY
    assert verdict("echo x > ../outside.txt").effect == Effect.DESTROY
    mounted = "echo x > /mnt/" + str(workdir)[0].lower() + str(Path(workdir).as_posix())[2:] + "/note.txt"
    assert verdict(mounted).effect == (Effect.MODIFY if Path(workdir).drive else Effect.DESTROY)  # тот же диск в записи WSL — только у рабочей области с буквой диска
    assert verdict("sort < in.txt | head").effect == Effect.READ
    assert verdict("cat <<'EOF' > /dev/null\nrm -rf /\nEOF").effect == Effect.READ
    assert verdict("python3 - <<'EOF' | tee >(gzip > out.gz)\nprint(1)\nEOF").commands == ["python3", "tee", "gzip"]


# --- разрешение правил (FR-FW-005, I-09) ---------------------------------------------------------------------


def test_resolve_effect_specific_scope_wins_but_ceiling_holds(workdir):
    deny = rule(DENY, ["shell"], commands=["git push*"])
    allow = rule(ALLOW, ["shell"], scope="session")
    assert resolve_effect([deny, allow])[0] == ALLOW  # deny обрабатывается движком раньше и сюда не попадает
    assert resolve_effect([rule(ASK, ["shell"]), allow]) == (ALLOW, allow, None)
    ceiling = rule(ASK, ["shell"], ceiling=True)
    effect, winner, held = resolve_effect([ceiling, allow])
    assert (effect, winner, held) == (ASK, allow, ceiling)
    assert resolve_effect([rule(ALLOW, ["shell"], priority=5), rule(ASK, ["shell"], priority=1)])[0] == ALLOW


def test_deny_is_never_overridden_and_explains_source(workdir):
    engine = PolicyEngine()
    request = shell_request("git push origin feature", workdir)
    rules = [rule(DENY, ["shell"], commands=["git push*"], text="push только людям"), rule(ALLOW, ["shell"], scope="session")]
    decision = engine.decide(request, context(workdir, rules=rules))
    assert decision.denied and decision.code == "rule.deny"
    assert "push только людям" in decision.explain() and "framework:test@1" in decision.explain()
    assert decision.to_dict()["reasons"][0]["rule"]["effect"] == DENY


def test_grant_from_human_lifts_question_but_not_deny_or_destroy(workdir, isolated_home):
    core = build(isolated_home)
    engine = PolicyEngine(PermissionsConfig(), grants=core["grants"])
    asked = shell_request("frobnicate-all --yes", workdir)  # неизвестная команда → UNKNOWN → вопрос
    assert engine.decide(asked, context(workdir)).needs_approval
    core["grants"].add("ses_policy", "shell", asked.matcher_key(), granted_by=HUMAN)
    granted = engine.decide(asked, context(workdir))
    assert granted.allowed and granted.via_grant and granted.granted_by["id"] == "pr_owner"
    destroy = shell_request("rm -rf /", workdir)
    core["grants"].add("ses_policy", "shell", destroy.matcher_key(), granted_by=HUMAN)
    assert engine.decide(destroy, context(workdir)).needs_approval  # destroy — всегда человек
    core["grants"].add("ses_policy", "shell", "shell:git push", granted_by=HUMAN)
    blocked = engine.decide(shell_request("git push origin feature", workdir), context(workdir, rules=[rule(DENY, ["shell"], commands=["git push*"])]))
    assert blocked.denied


def test_grant_by_agent_is_ignored(workdir, isolated_home):
    """Одобрение, выданное агентом, не действует: гейт поднимает только человек (FR-ROLE-002, FR-ROLE-007)."""
    core = build(isolated_home)
    engine = PolicyEngine(PermissionsConfig(), grants=core["grants"])
    asked = shell_request("frobnicate-all --yes", workdir)
    core["grants"].add("ses_policy", "shell", asked.matcher_key(), granted_by=AGENT)
    assert engine.decide(asked, context(workdir)).needs_approval


# --- судья (FR-ROLE-012, FR-ROLE-013) ------------------------------------------------------------------------


class FakeJudge:
    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.calls = 0

    async def review(self, request: Any, decision: Any, ctx: Any) -> dict[str, Any] | None:
        self.calls += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


YES = {"allowed": True, "confidence": 0.95, "summary": "обычный прогон тестов", "model": "fake-model"}


@async_test
async def test_judge_shadow_logs_but_does_not_decide(workdir, isolated_home):
    core = build(isolated_home)
    judge = FakeJudge(YES)
    engine = PolicyEngine(PermissionsConfig(judge="shadow"), judge=judge, ledger=core["ledger"])
    request = shell_request("frobnicate-all --yes", workdir)
    decision = await engine.review(request, engine.decide(request, context(workdir)), context(workdir))
    assert decision.needs_approval and judge.calls == 1
    entries = core["ledger"].query(point="policy.judge")
    assert len(entries) == 1 and entries[0].mode == "shadow" and entries[0].baseline == "ask"
    assert entries[0].answer["model"] == "fake-model" and entries[0].answer["allowed"] is True
    assert core["ledger"].compare("policy.judge")["disagree"] == 1  # судья хочет разрешить, политика спросила


@async_test
async def test_judge_active_approves_only_contained_actions(workdir, isolated_home):
    core = build(isolated_home)
    judge = FakeJudge(YES)
    engine = PolicyEngine(PermissionsConfig(judge="active"), judge=judge, ledger=core["ledger"])
    request = shell_request("frobnicate-all --yes", workdir)
    decision = await engine.review(request, engine.decide(request, context(workdir)), context(workdir))
    assert decision.allowed and decision.code == "judge.approved" and "обычный прогон тестов" in decision.explain()
    external = PolicyRequest("github__create_issue", {}, CallAspects(effect=Effect.ADDITIVE, risk_level=RiskLevel.UNKNOWN), risk_class="external")
    assert engine.contained(external, context(workdir)) is False
    no_sandbox = engine.contained(request, context(workdir, sandbox_available=False))
    assert no_sandbox is False
    destroy = shell_request("rm -rf /", workdir)
    before = judge.calls
    assert (await engine.review(destroy, engine.decide(destroy, context(workdir)), context(workdir))).needs_approval
    assert judge.calls == before  # необратимое до судьи не доходит


@async_test
async def test_judge_silence_and_doubt_keep_the_question(workdir, isolated_home):
    core = build(isolated_home)
    request = shell_request("frobnicate-all --yes", workdir)
    for answer in (None, RuntimeError("шлюз недоступен"), {"allowed": True, "confidence": 0.4, "summary": "сомневаюсь"}):
        engine = PolicyEngine(PermissionsConfig(judge="active", judge_timeout_s=1.0), judge=FakeJudge(answer), ledger=core["ledger"])
        decision = await engine.review(request, engine.decide(request, context(workdir)), context(workdir))
        assert decision.needs_approval
    off = PolicyEngine(PermissionsConfig(judge="off"), judge=FakeJudge(YES))
    assert (await off.review(request, off.decide(request, context(workdir)), context(workdir))).needs_approval


# --- хранилище правил и автономия (FR-ROLE-008) --------------------------------------------------------------


def test_agents_tighten_rules_and_humans_loosen(workdir, isolated_home):
    """Сессия и агент ужесточают правила свободно, ослаблять их может только человек (FR-ROLE-008, FR-ROLE-002)."""
    core = build(isolated_home)
    store = core["rules"]
    own = store.add({"effect": DENY, "tools": ["shell"], "match": ["git push*"], "text": "без push"}, scope="session", actor=AGENT, session_id="ses_1")
    assert own.effect == DENY
    with pytest.raises(PolicyAskRequired):
        store.add({"effect": ALLOW, "tools": ["shell"]}, scope="session", actor=AGENT, session_id="ses_1")
    approved = store.add({"effect": ALLOW, "tools": ["shell"], "text": "с одобрения"}, scope="session", actor=AGENT, session_id="ses_1", approved_by=HUMAN)
    assert approved.effect == ALLOW
    human_rule = store.add({"effect": ASK, "tools": ["fs_write"], "text": "спрашивать запись"}, scope="session", actor=HUMAN, session_id="ses_1")
    assert [r.id for r in store.for_session("ses_1")] == [own.id, approved.id, human_rule.id]
    with pytest.raises(PolicyAskRequired):
        store.deactivate(human_rule.id, actor=AGENT)  # чужое ужесточение агент не снимает
    store.deactivate(own.id, actor=AGENT)  # собственное — может
    store.deactivate(human_rule.id, actor=HUMAN)
    assert [r.id for r in store.for_session("ses_1")] == [approved.id]
    actions = {a["action"] for a in core["audit"].find(limit=50)}
    assert {"policy.rule_added", "policy.rule_removed"} <= actions
    with pytest.raises(HumanOnly):
        store.add({"effect": ALLOW}, scope="system", actor=AGENT)
    with pytest.raises(PolicyAskRequired):
        store.add(config_rules([{"effect": ALLOW, "tools": ["shell"]}])[0], scope="session", actor=AGENT, session_id="ses_1")


def test_session_mode_agent_lowers_human_raises(isolated_home):
    """Режим сессии: агент лишь понижает автономию, повышает — только человек (FR-ROLE-008, FR-ROLE-002)."""
    sessions = build(isolated_home)["sessions"]
    session = sessions.create(cwd=str(isolated_home.root))
    sessions.set_mode(session.id, MODE_PLAN, by=Principal("pr_agent", "agent", "Агент"))
    with pytest.raises(HumanOnly):
        sessions.set_mode(session.id, MODE_DEFAULT, by=Principal("pr_agent", "agent", "Агент"))
    assert sessions.require(session.id).mode == MODE_PLAN
    sessions.set_mode(session.id, MODE_AUTO, by=Principal("pr_owner", "human", "Владелец", True))
    sessions.set_mode(session.id, MODE_PLAN, by=Principal("pr_agent", "agent", "Агент"))
    with pytest.raises(ValidationError):
        sessions.set_mode(session.id, "yolo", by=Principal("pr_owner", "human", "Владелец", True))
    kinds = [e.payload.get("kind") for e in sessions.history(session.id)]
    assert kinds == ["mode_changed"] * 3


def test_project_trust_requires_a_human_principal(isolated_home, workdir):
    core = build(isolated_home)
    project = core["projects"].register(workdir)
    with pytest.raises(HumanOnly):
        core["projects"].set_trusted(project.id, True, by=core["agent_principal"])
    assert core["projects"].set_trusted(project.id, True, by=core["owner"]).trusted
    assert core["projects"].set_trusted(project.id, False, by=core["agent_principal"]).trusted is False


# --- режимы и классы риска в движке --------------------------------------------------------------------------


def test_plan_mode_blocks_writes_by_policy_not_prompt(workdir):
    engine = PolicyEngine()
    edit = fs_request("fs_edit", "src/app.py", workdir, effect=Effect.MODIFY, level=RiskLevel.MEDIUM)
    blocked = engine.decide(edit, context(workdir, mode=MODE_PLAN))
    assert blocked.denied and blocked.code == "plan.mode"
    assert "Предложите план" in blocked.next_step
    assert engine.decide(fs_request("fs_read", "README.md", workdir), context(workdir, mode=MODE_PLAN)).allowed
    assert engine.decide(edit, context(workdir, mode=MODE_DEFAULT)).allowed
    ambiguous = engine.decide(fs_request("fs_read", "service-account.json", workdir), context(workdir))
    assert ambiguous.needs_approval and ambiguous.grantable and ambiguous.approver == "human"


def test_sandbox_fail_closed_and_owner_debug_level(workdir):
    engine = PolicyEngine()
    request = shell_request("ls -la", workdir)
    closed = engine.decide(request, context(workdir, sandbox_available=False))
    assert closed.denied and closed.code == "sandbox.unavailable" and "fail-closed" in closed.explain()
    assert engine.decide(request, context(workdir, sandbox_available=False, sandbox_level="none")).denied
    debug = engine.decide(request, context(workdir, sandbox_level="none"))
    assert debug.allowed and debug.code == "sandbox.disabled-by-owner"


def test_human_only_tools_and_unknown_risk(workdir):
    """Инструмент, доступный только человеку, агенту недоступен; инструмент без класса риска подтверждается (FR-ROLE-002, FR-ROLE-014)."""
    engine = PolicyEngine()
    tool = fs_request("secrets_set", "x", workdir, human_only=True)
    assert engine.decide(tool, context(workdir)).code == "policy.human-only"
    assert engine.decide(fs_request("secrets_set", "x", workdir, human_only=True, actor_kind="human"), context(workdir)).allowed
    mcp = PolicyRequest("notes__save", {}, CallAspects(effect=Effect.ADDITIVE, risk_level=RiskLevel.UNKNOWN), risk_class="external")
    assert engine.decide(mcp, context(workdir)).code == "risk.level"  # MCP без аннотаций (FR-EXT-003)


def test_thresholds_by_config(workdir):
    """Порог подтверждения по классу риска задаётся конфигурацией: low строже, never и снятый unknown — свободнее (FR-ROLE-014)."""
    strict = PolicyEngine(PermissionsConfig(confirm_above="low"))
    loose = PolicyEngine(PermissionsConfig(confirm_above="never", unknown_confirm=False))
    build_cmd = shell_request("npm test", workdir)
    assert strict.decide(build_cmd, context(workdir)).needs_approval
    assert loose.decide(shell_request("frobnicate-all --yes", workdir), context(workdir)).allowed
    assert loose.decide(shell_request("rm -rf /", workdir), context(workdir)).needs_approval  # destroy не отключается порогом
    auto = PolicyEngine(PermissionsConfig(confirm_above="low"))
    assert auto.decide(build_cmd, context(workdir, mode=MODE_AUTO)).allowed
    assert auto.decide(shell_request("frobnicate-all --yes", workdir), context(workdir, mode=MODE_AUTO)).needs_approval
