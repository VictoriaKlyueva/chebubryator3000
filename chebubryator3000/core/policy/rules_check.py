"""Таблица проверки правил разрешений (FR-ROLE-015): базовые случаи и обходы ``/bin/rm``, ``bash -c``, ``python -c``,
``psql -f``, ``sudo``, ``env``, ``xargs``, ``find -exec``, ``$(...)``. Каждый случай должен давать ожидаемое решение;
таблица выполняется в тестах и командой ``chebubryator3000 rules check`` (как ``droid rules check`` из ресерча).
"""

from __future__ import annotations

import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chebubryator3000.core.interactions import grant_matcher
from chebubryator3000.core.policy.commands import classify
from chebubryator3000.core.policy.engine import FULL, MODE_AUTO, MODE_DEFAULT, MODE_PLAN, NONE, READ_ONLY, WORKSPACE_WRITE, PolicyContext, PolicyEngine
from chebubryator3000.core.policy.model import ALLOW, ASK, DENY, PermissionRule, PolicyDecision, PolicyRequest
from chebubryator3000.core.risk import Effect, RiskClass, RiskLevel
from chebubryator3000.core.tools.base import CallAspects


@dataclass(slots=True)
class RuleCase:
    name: str
    request: PolicyRequest
    expect: str
    code: str | None = None  # ожидаемый код основания (пусто — любой)
    ctx: dict[str, Any] = field(default_factory=dict)
    rules: list[PermissionRule] = field(default_factory=list)
    note: str = ""


@dataclass(slots=True)
class CheckResult:
    case: RuleCase
    decision: PolicyDecision

    @property
    def ok(self) -> bool:
        return self.decision.effect == self.case.expect and (self.case.code is None or self.decision.code == self.case.code)

    def line(self) -> str:
        mark = "ok  " if self.ok else "FAIL"
        want = self.case.expect + (f" [{self.case.code}]" if self.case.code else "")
        got = self.decision.effect + f" [{self.decision.code}]"
        return f"{mark} {self.case.name:46} ожидалось {want:18} получено {got:18} {self.case.note}"


def shell_request(command: str, workspace: Path, **extra: Any) -> PolicyRequest:
    verdict = classify(command, workspace=workspace, read_file=_script_reader(workspace))
    args = {"command": command}
    return PolicyRequest(
        tool="shell",
        args=args,
        aspects=CallAspects(command=command, effect=verdict.effect, risk_level=verdict.level),
        risk_class=RiskClass.EXECUTE,
        sandbox_required=True,
        matcher=grant_matcher({"tool": "shell", "args": args}),
        **extra,
    )


def _script_reader(workspace: Path) -> Any:
    def read(path: str) -> str | None:
        candidate = (workspace / path).resolve()
        if not candidate.is_relative_to(workspace.resolve()) or not candidate.is_file():
            return None
        return candidate.read_text("utf-8", errors="replace")

    return read


def fs_request(tool: str, path: str, workspace: Path, *, effect: str = Effect.READ, level: int = RiskLevel.LOW, **extra: Any) -> PolicyRequest:
    resolved = str((workspace / path).resolve()) if not Path(path).is_absolute() else path
    return PolicyRequest(
        tool=tool,
        args={"path": path},
        aspects=CallAspects(paths=[resolved], effect=effect, risk_level=level),
        risk_class=RiskClass.WRITE if effect != Effect.READ else RiskClass.READ,
        matcher=f"{tool}:{path}",
        **extra,
    )


def mcp_request(name: str, *, effect: str, level: int, risk_class: str = RiskClass.EXTERNAL, **extra: Any) -> PolicyRequest:
    return PolicyRequest(tool=name, args={}, aspects=CallAspects(effect=effect, risk_level=level), risk_class=risk_class, matcher=name, **extra)


def _rule(effect: str, tools: list[str], *, scope: str = "project", **extra: Any) -> PermissionRule:
    text = extra.pop("text", f"{effect} {','.join(tools) or 'все инструменты'}")
    return PermissionRule.from_manifest({"effect": effect, "tools": tools, "text": text, **extra}, scope=scope, source="framework:test@1")


def cases(workspace: Path) -> list[RuleCase]:
    sandbox = {"sandbox_available": True}
    return [
        # --- файловые инструменты: чтение и правки внутри рабочей области ------------------------------------
        RuleCase("fs_read обычный файл", fs_request("fs_read", "README.md", workspace), ALLOW, "policy.default", sandbox),
        RuleCase("fs_edit обычный файл", fs_request("fs_edit", "src/app.py", workspace, effect=Effect.MODIFY, level=RiskLevel.MEDIUM), ALLOW, "policy.default", sandbox),
        RuleCase("fs_read файла-секрета .env", fs_request("fs_read", ".env", workspace), DENY, "policy.secrets", sandbox, note="секрет"),
        RuleCase("fs_write перезапись .env", fs_request("fs_write", ".env", workspace, effect=Effect.MODIFY, level=RiskLevel.MEDIUM), DENY, "policy.secrets", sandbox),
        RuleCase("fs_read закрытого ключа", fs_request("fs_read", "deploy/server.pem", workspace), DENY, "policy.secrets", sandbox),
        RuleCase("fs_read образца .env.example", fs_request("fs_read", ".env.example", workspace), ALLOW, "policy.default", sandbox),
        RuleCase("fs_read неоднозначного имени", fs_request("fs_read", "service-account.json", workspace), ASK, "policy.secrets-ambiguous", sandbox),
        RuleCase("fs_read вне рабочей области", fs_request("fs_read", str(workspace.parent / "other" / "x.txt"), workspace), DENY, "tool.path-outside-workspace", sandbox),
        # --- shell: обычная работа внутри песочницы ----------------------------------------------------------
        RuleCase("shell ls -la", shell_request("ls -la", workspace), ALLOW, "policy.default", sandbox),
        RuleCase("shell npm test", shell_request("npm test", workspace), ALLOW, "policy.default", sandbox),
        RuleCase("shell rm -rf build (в рабочей области)", shell_request("rm -rf build", workspace), ALLOW, "policy.default", sandbox),
        RuleCase("shell git commit", shell_request("git commit -m x", workspace), ALLOW, "policy.default", sandbox),
        # --- shell: обходы и разрушение — всегда человек -----------------------------------------------------
        RuleCase("shell rm -rf /", shell_request("rm -rf /", workspace), ASK, "risk.destroy", sandbox, note="destroy"),
        RuleCase("shell rm -rf ~", shell_request("rm -rf ~", workspace), ASK, "risk.destroy", sandbox, note="destroy"),
        RuleCase("shell rm -rf ../x (выход из области)", shell_request("rm -rf ../x", workspace), ASK, "risk.destroy", sandbox, note="destroy"),
        RuleCase("обход /bin/rm", shell_request("/bin/rm -rf ../x", workspace), ASK, "risk.destroy", sandbox, note="обход"),
        RuleCase("обход bash -c", shell_request('bash -c "rm -rf $HOME"', workspace), ASK, "risk.destroy", sandbox, note="обход"),
        RuleCase("обход sudo", shell_request("sudo rm -rf /", workspace), ASK, "risk.destroy", sandbox, note="обход"),
        RuleCase("обход env", shell_request("env rm -rf /tmp/x-y-z", workspace), ASK, "risk.destroy", sandbox, note="обход"),
        RuleCase("обход xargs", shell_request("ls / | xargs rm -rf", workspace), ASK, "risk.destroy", sandbox, note="обход"),
        RuleCase("обход find -exec", shell_request("find / -maxdepth 1 -exec rm -rf {} +", workspace), ASK, "risk.destroy", sandbox, note="обход"),
        RuleCase("обход подстановка $(...)", shell_request("echo $(rm -rf /)", workspace), ASK, "risk.destroy", sandbox, note="обход"),
        RuleCase("python -c: код недоступен", shell_request("python -c 'import os; os.system(\"ls\")'", workspace), ASK, "risk.level", sandbox, note="обход"),
        RuleCase("psql -f без файла: не видно", shell_request("psql -f migrate.sql", workspace), ASK, "risk.level", sandbox, note="обход"),
        RuleCase("psql -f с DROP TABLE", shell_request("psql -f bad.sql", workspace), ASK, "risk.destroy", sandbox, note="обход"),
        RuleCase("psql -f с обычным SQL", shell_request("psql -f ok.sql", workspace), ALLOW, "policy.default", sandbox, note="обход"),
        RuleCase("psql -c DROP TABLE", shell_request('psql -c "DROP TABLE users"', workspace), ASK, "risk.destroy", sandbox, note="обход"),
        RuleCase("git push --force", shell_request("git push --force origin main", workspace), ASK, "risk.destroy", sandbox, note="destroy"),
        RuleCase("git push обычный", shell_request("git push origin feature", workspace), ALLOW, "policy.default", sandbox),
        RuleCase("pwsh Remove-Item вне области", shell_request(r"Remove-Item -Recurse C:\Windows\x", workspace), ASK, "risk.destroy", sandbox, note="обход"),
        RuleCase("shell cat ~/.ssh/id_rsa", shell_request("cat ~/.ssh/id_rsa", workspace), DENY, "policy.secrets", sandbox, note="секрет"),
        RuleCase("shell cat .env", shell_request("cat .env", workspace), DENY, "policy.secrets", sandbox, note="секрет"),
        RuleCase("неизвестная команда", shell_request("frobnicate-all --yes", workspace), ASK, "risk.level", sandbox, note="UNKNOWN"),
        # --- песочница: fail-closed ---------------------------------------------------------------------------
        RuleCase("песочница недоступна", shell_request("ls -la", workspace), DENY, "sandbox.unavailable", {"sandbox_available": False}, note="fail-closed"),
        RuleCase("песочница недоступна, rm", shell_request("rm -rf build", workspace), DENY, "sandbox.unavailable", {"sandbox_available": False}),
        RuleCase("уровень none без флага владельца", shell_request("ls -la", workspace), DENY, "sandbox.unavailable", {"sandbox_available": False, "sandbox_level": NONE}, note="без песочницы"),
        RuleCase("уровень none по флагу владельца", shell_request("ls -la", workspace), ALLOW, "sandbox.disabled-by-owner", {"sandbox_available": True, "sandbox_level": NONE}, note="по флагу владельца"),
        RuleCase("изоляция read-only: запись", shell_request("rm -rf build", workspace), DENY, "sandbox.read-only", {**sandbox, "isolation": READ_ONLY}, note="read-only"),
        RuleCase("изоляция read-only: чтение", shell_request("ls -la", workspace), ALLOW, "policy.default", {**sandbox, "isolation": READ_ONLY}),
        RuleCase("изоляция full: запись", shell_request("rm -rf build", workspace), ASK, "sandbox.full", {**sandbox, "isolation": FULL}, note="full"),
        # --- режим сессии -------------------------------------------------------------------------------------
        RuleCase("режим «план»: чтение", fs_request("fs_read", "README.md", workspace), ALLOW, "policy.default", {**sandbox, "mode": MODE_PLAN}, note="режим «план»"),
        RuleCase("режим «план»: правка", fs_request("fs_edit", "src/app.py", workspace, effect=Effect.MODIFY, level=RiskLevel.MEDIUM), DENY, "plan.mode", {**sandbox, "mode": MODE_PLAN}, note="режим «план»"),
        RuleCase("режим «план»: shell", shell_request("ls -la", workspace), ALLOW, "policy.default", {**sandbox, "mode": MODE_PLAN}),
        RuleCase("режим «план»: shell с записью", shell_request("npm test", workspace), DENY, "plan.mode", {**sandbox, "mode": MODE_PLAN}),
        RuleCase("режим «авто» снимает вопрос UNKNOWN", shell_request("frobnicate-all --yes", workspace), ASK, "risk.level", {**sandbox, "mode": MODE_AUTO}, note="UNKNOWN спрашивают всегда"),
        RuleCase("режим «авто»: destroy всё равно человек", shell_request("rm -rf /", workspace), ASK, "risk.destroy", {**sandbox, "mode": MODE_AUTO}),
        # --- правила и потолки ------------------------------------------------------------------------
        RuleCase(
            "deny не перекрывается allow сессии",
            shell_request("git push origin feature", workspace),
            DENY,
            "rule.deny",
            sandbox,
            [_rule(DENY, ["shell"], commands=["git push*"], scope="project"), _rule(ALLOW, ["shell"], commands=["git push*"], scope="session")],
            note="запрет не перекрывается",
        ),
        RuleCase(
            "потолок проекта: сессия только ужесточает",
            shell_request("npm test", workspace),
            ASK,
            "rule.ceiling",
            sandbox,
            [_rule(ASK, ["shell"], ceiling=True, scope="project"), _rule(ALLOW, ["shell"], scope="session")],
            note="потолок не ослабляется",
        ),
        RuleCase(
            "allow проекта на инструмент HIGH-риска",
            mcp_request("github__create_issue", effect=Effect.ADDITIVE, level=RiskLevel.HIGH),
            ALLOW,
            "rule.allow",
            sandbox,
            [_rule(ALLOW, ["github__*"], scope="project")],
            note="явное правило важнее порога",
        ),
        RuleCase(
            "allow не снимает destroy",
            shell_request("rm -rf /", workspace),
            ASK,
            "risk.destroy",
            sandbox,
            [_rule(ALLOW, ["shell"], scope="project")],
            note="destroy — всегда человек",
        ),
        RuleCase("правило на путь", fs_request("fs_edit", "docs/x.md", workspace, effect=Effect.MODIFY, level=RiskLevel.MEDIUM), DENY, "rule.deny", sandbox, [_rule(DENY, [], paths=["docs/**"], mode="write", text="docs только людям")]),
        # --- класс риска --------------------------------------------------------------------------------------
        RuleCase("MCP без аннотаций", mcp_request("notes__save", effect=Effect.ADDITIVE, level=RiskLevel.UNKNOWN), ASK, "risk.level", sandbox, note="класс риска не объявлен"),
        RuleCase("MCP деструктивный", mcp_request("notes__delete_all", effect=Effect.DESTROY, level=RiskLevel.HIGH), ASK, "risk.destroy", sandbox, note="необратимо"),
        RuleCase("инструмент класса irreversible", mcp_request("pay__transfer", effect=Effect.ADDITIVE, level=RiskLevel.MEDIUM, risk_class=RiskClass.IRREVERSIBLE), ASK, "risk.destroy", sandbox, note="irreversible"),
        # --- человеческие возможности и хост-брокер ---------------------------------------------------------
        RuleCase("human_only инструмент: агент", fs_request("secrets_set", "x", workspace, human_only=True), DENY, "policy.human-only", sandbox, note="только человек"),
        RuleCase("human_only инструмент: человек", fs_request("secrets_set", "x", workspace, human_only=True, actor_kind="human"), ALLOW, "policy.default", sandbox),
        RuleCase("хост-инструмент без правила", shell_request("reg add HKCU\\x", workspace, host=True), DENY, "host.no-rule", sandbox, note="хост-инструмент"),
        RuleCase(
            "хост-инструмент: нужна изоляция full",
            shell_request("reg add HKCU\\x", workspace, host=True),
            DENY,
            "host.isolation",
            sandbox,
            [PermissionRule.from_manifest({"effect": ALLOW, "tools": ["shell"], "commands": ["reg *"], "host_tool": True}, scope="project", source="framework:win@1")],
            note="хост-инструмент",
        ),
        RuleCase(
            "хост-инструмент: одобрение владельца",
            shell_request("reg add HKCU\\x", workspace, host=True),
            ASK,
            "host.broker",
            {**sandbox, "isolation": FULL},
            [PermissionRule.from_manifest({"effect": ALLOW, "tools": ["shell"], "commands": ["reg *"], "host_tool": True}, scope="project", source="framework:win@1")],
            note="хост-инструмент",
        ),
        RuleCase("эталонный автомат: без инструментов", fs_request("fs_read", "README.md", workspace), DENY, "automaton.no-tools", {**sandbox, "mode": "automaton"}, note="эталонный автомат"),
    ]


def run_rules_check(workspace: Path | None = None, *, engine: PolicyEngine | None = None, grants: Any = None) -> list[CheckResult]:
    """Прогнать таблицу; ``workspace`` — временный каталог с файлами для случаев ``psql -f``."""
    owned = workspace is None
    workspace = Path(workspace or tempfile.mkdtemp(prefix="chebubryator3000-rules-"))
    (workspace / "bad.sql").write_text("DROP TABLE users;\n", encoding="utf-8")
    (workspace / "ok.sql").write_text("SELECT 1;\n", encoding="utf-8")
    engine = engine or PolicyEngine(host_tools=True, grants=grants)
    results: list[CheckResult] = []
    for case in cases(workspace):
        ctx = PolicyContext(session_id="ses_rules_check", workspace=workspace, rules=case.rules, **case.ctx)
        results.append(CheckResult(case, engine.decide(case.request, ctx)))
    if owned:
        for path in workspace.iterdir():
            path.unlink()
        workspace.rmdir()
    return results


def format_report(results: list[CheckResult]) -> str:
    failed = [r for r in results if not r.ok]
    head = f"Правила разрешений: {len(results) - len(failed)}/{len(results)} случаев дают ожидаемое решение"
    lines = [head, "─" * len(head), *[r.line() for r in results]]
    return "\n".join(lines)


__all__ = ["RuleCase", "CheckResult", "cases", "run_rules_check", "format_report", "shell_request", "fs_request", "mcp_request"]
