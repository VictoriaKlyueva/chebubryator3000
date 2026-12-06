"""Движок политики разрешений: правила → (судья) → политика → песочница (ADR-0011, ADR-0023).

Решение детерминировано и объяснимо (FR-UI-016): каждое основание — код, текст, правило и его источник.
Проверки идут от непреложного к настраиваемому; итог — самый строгий эффект среди всех оснований:

1. Возможности только для человека (``human_only``): агент отклоняется (FR-ROLE-002).
2. Секреты: чтение и правка файлов-секретов запрещены (I-17); неоднозначные имена — вопрос человеку.
   Пути вне рабочей области; потолки профиля агента — разрешённые пути и домены (FR-ROLE-016).
3. ``deny`` правил всех областей не перекрывается ничем (I-09); инструмент вне набора профиля и фреймворков закрыт.
4. Хост-брокер: явное правило ``host_tool`` + изоляция ``full`` + одобрение владельца; иначе запрет (ADR-0015).
5. Режим «план»: правки и shell запрещены политикой, а не промптом (FR-CORE-015).
6. Песочница: требуется и недоступна — отказ «закрыто» (I-02); ``none`` — только по флагу владельца (FR-SBX-006).
7. ``ask`` / ``allow`` правил с потолками: нижние области только ужесточают (FR-ROLE-008, FR-FW-005).
8. Класс риска: ``destroy`` — всегда человек; ``UNKNOWN`` — по умолчанию спрашивают (FR-ROLE-014, FR-ROLE-018).
9. Разрешение «на сессию», выданное человеком (FR-UI-005), — кроме неперекрываемых вопросов.

Судья (FR-ROLE-012) — отдельный шаг после правил и песочницы: off / shadow / active. Он не граница безопасности,
поэтому в active снимает только вопрос о действии, которое полностью удерживается песочницей или ядром.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from chebubryator3000.core.config import PermissionsConfig
from chebubryator3000.core.interactions import SessionGrants
from chebubryator3000.core.paths import is_within, secret_tier, secret_tier_in_text
from chebubryator3000.core.policy.matcher import describe, matches_domains, matches_tool, path_ceiling, rule_matches
from chebubryator3000.core.policy.model import (
    ALLOW,
    ASK,
    DENY,
    LEVEL_NAMES,
    MODE_AUTOMATON,
    MODE_AUTO,
    MODE_DEFAULT,
    MODE_PLAN,
    SCOPE_ORDER,
    STRICTNESS,
    PermissionRule,
    PolicyDecision,
    PolicyRequest,
)
from chebubryator3000.core.risk import EFFECT_ORDER, Effect, RiskClass, RiskLevel, confirm_required
from chebubryator3000.core.telemetry import get_logger

log = get_logger("policy")

READ_ONLY = "read-only"
WORKSPACE_WRITE = "workspace-write"
FULL = "full"
CONTAINER = "container"
VM = "vm"
NONE = "none"
LEVEL_NONE = "none"
ISOLATION_STRICTNESS: dict[str, int] = {READ_ONLY: 0, WORKSPACE_WRITE: 1, FULL: 2}
THRESHOLD_STRICTNESS: dict[str, int] = {"low": 0, "medium": 1, "high": 2, "never": 3}

RulesProvider = Callable[[str], Sequence[PermissionRule]]


@dataclass(slots=True)
class PolicyContext:
    """Обстановка вызова: сессия, режим, правила областей, состояние песочницы и идентификаторы хода.

    ``ceilings`` — потолки действующих фреймворков (режим, изоляция, сеть, порог подтверждений): они только
    ужесточают, что бы ни говорил конфиг владельца или сессия (I-09)."""

    session_id: str
    workspace: Path
    mode: str = MODE_DEFAULT
    rules: Sequence[PermissionRule] | None = None  # None — взять у провайдера движка (правила областей сессии)
    sandbox_available: bool = False
    sandbox_level: str = CONTAINER
    isolation: str = WORKSPACE_WRITE
    step: str | None = None
    read_roots: Sequence[Path] = ()
    cwd: Path | None = None
    project_id: str | None = None
    run_id: str | None = None
    task_id: str | None = None
    trace_id: str | None = None
    interface: str | None = None
    ceilings: dict[str, Any] | None = None


class PolicyJudge(Protocol):
    """Судья-классификатор: ``allowed`` / ``confidence`` / ``summary`` или ``None`` (нет ответа — решение остаётся)."""

    async def review(self, request: PolicyRequest, decision: PolicyDecision, ctx: PolicyContext) -> dict[str, Any] | None: ...  # pragma: no cover - интерфейс


def resolve_effect(matched: Sequence[PermissionRule]) -> tuple[str, PermissionRule | None, PermissionRule | None]:
    """Эффект правил для вызова (FR-FW-005): ``(эффект, решившее правило, потолок)``.

    Области идут система → проект → сессия → разовое указание: более низкая область переопределяет верхнюю
    (внутри области — приоритет, при равенстве — строже), но остаётся не мягче потолков верхних областей.
    ``deny`` сюда не попадает — он обрабатывается раньше и не перекрывается.
    """
    scopes: dict[int, list[PermissionRule]] = {}
    for rule in matched:
        scopes.setdefault(SCOPE_ORDER.get(rule.scope, 3), []).append(rule)
    effect: str | None = None
    winner: PermissionRule | None = None
    ceiling, ceiling_rule = ALLOW, None
    for index in sorted(scopes):
        group = scopes[index]
        candidates = [r for r in group if not r.ceiling]
        if candidates:
            best = max(candidates, key=lambda r: (r.priority, STRICTNESS[r.effect]))
            effect, winner = best.effect, best
        for rule in group:
            if rule.ceiling and STRICTNESS[rule.effect] > STRICTNESS[ceiling]:
                ceiling, ceiling_rule = rule.effect, rule
        if effect is not None:
            effect = stricter(effect, ceiling)
    return effect or ALLOW, winner, ceiling_rule


def stricter(*effects: str) -> str:
    """Самый строгий из эффектов (ансамбль проверок — максимум строгости, ADR-0023); без оснований — ``allow``."""
    return max(effects, key=lambda e: STRICTNESS.get(e, STRICTNESS[DENY]), default=ALLOW)


class PolicyEngine:
    def __init__(
        self,
        config: PermissionsConfig | None = None,
        *,
        grants: SessionGrants | None = None,
        rules_provider: RulesProvider | None = None,
        builtin_rules: Sequence[PermissionRule] = (),
        judge: PolicyJudge | None = None,
        ledger: Any = None,
        host_tools: bool = False,
        audit: Any = None,
    ) -> None:
        self.config = config or PermissionsConfig()
        self.grants = grants
        self.rules_provider = rules_provider
        self.builtin_rules = list(builtin_rules)
        self.judge = judge
        self.ledger = ledger
        self.host_tools = host_tools
        self.audit = audit

    # --- детерминированная часть -------------------------------------------------------------------------------
    def decide(self, request: PolicyRequest, ctx: PolicyContext) -> PolicyDecision:
        reasons: list[dict[str, Any]] = []
        effect_of = request.aspects.effect or Effect.READ
        level = request.aspects.risk_level if request.aspects.risk_level is not None else RiskLevel.UNKNOWN

        def add(effect: str, code: str, text: str, **extra: Any) -> None:
            reasons.append({"effect": effect, "code": code, "text": text, **extra})

        # 1. Возможности только для человека
        if request.human_only and request.actor_kind != "human":
            add(DENY, "policy.human-only", f"«{request.tool}» — возможность, доступная только человеку (I-05)", next_step="Агент не может выполнить это действие: обратитесь к человеку")
        # 2. Секреты и пути вне рабочей области
        ceilings = ctx.ceilings or {}
        network = bool(request.aspects.domains) or request.risk_class == RiskClass.EXTERNAL
        if ceilings.get("network") == NONE and network:
            add(DENY, "ceiling.network", "Сеть закрыта фреймворком сессии: исходящие вызовы запрещены (I-09)", next_step="Внешние системы доступны только шагами процедуры через аутбокс")
        tiers = [tier for tier in (secret_tier(p) for p in request.aspects.paths) if tier]
        if request.aspects.command:
            command_tier = secret_tier_in_text(request.aspects.command)
            if command_tier:
                tiers.append(command_tier)
        if "deny" in tiers:
            add(DENY, "policy.secrets", "Файл с секретами: чтение и правка агентом запрещены (I-17)", next_step="Не читайте секреты: ключи передаются инструментам коннекторов, а не модели")
        elif "ask" in tiers:
            add(ASK, "policy.secrets-ambiguous", "Команда или путь похожи на файл с учётными данными — нужно подтверждение человека")
        outside = [p for p in request.aspects.paths if not self._allowed_path(p, ctx)]
        if outside:
            add(DENY, "tool.path-outside-workspace", f"Путь вне рабочей области: {outside[0]}", next_step=f"Работайте внутри {ctx.workspace}")
        # Потолок профиля агента (FR-ROLE-016): профиль разрешений сужает пути и сеть, открытые сессией
        for raw in request.aspects.paths:
            verdict = path_ceiling(ceilings.get("paths") or {}, str(self._absolute(raw, ctx)), ctx.workspace, write=effect_of != Effect.READ)
            if verdict:
                add(DENY, "profile.path", f"{verdict} (I-09)", next_step="Профиль агента ограничивает рабочую область: работайте в разрешённых папках")
                break
        if network:
            closed, opened = ceilings.get("network_deny") or [], ceilings.get("network_allow")
            if closed and matches_domains(closed, request):
                add(DENY, "profile.network", f"Домен закрыт профилем агента: {', '.join(request.aspects.domains)}")
            elif opened is not None and not matches_domains(opened, request):
                add(DENY, "profile.network", f"Профиль агента разрешает сеть только для: {', '.join(opened)}")
        # 3. Запреты правил и потолок набора инструментов (профиль агента, ресурсы фреймворков)
        ceiling_tools = ceilings.get("tools") or {}
        if (bool(ceiling_tools.get("deny")) and matches_tool(ceiling_tools["deny"], request)) or not matches_tool(ceiling_tools.get("allow"), request):
            add(DENY, "ceiling.tool", f"Инструмент «{request.tool}» не входит в набор, разрешённый профилем агента и фреймворками сессии (I-09)", next_step="Работайте инструментами из предложенного списка")
        matched = [r for r in (*self.builtin_rules, *self.rules(ctx)) if rule_matches(r, request, ctx.workspace)]
        for rule in sorted((r for r in matched if r.effect == DENY), key=_rule_order):
            add(DENY, "rule.deny", f"Правило {_rule_title(rule)}: {describe(rule)}", rule=rule, source=rule.source)
        if any(r["effect"] == DENY for r in reasons):
            return self._finish(request, ctx, reasons, effect_of, level)

        # 4. Хост-брокер (ADR-0015)
        if request.host:
            if not self.host_tools:
                add(DENY, "host.disabled", "Хост-брокер выключен (ADR-0015): инструмент исполняется только в песочнице")
            elif EFFECT_ORDER.get(effect_of, 0) < EFFECT_ORDER[Effect.MODIFY]:
                add(DENY, "host.effect", "Хост-инструмент должен объявлять эффект не ниже «изменение» (ADR-0015)")
            elif not any(r.host_tool for r in matched):
                add(DENY, "host.no-rule", "Нет явного правила host_tool для этого инструмента: на хосте оно не исполняется")
            elif ctx.isolation != FULL:
                add(DENY, "host.isolation", "Для исполнения на хосте нужен профиль изоляции full (ADR-0015)")
            else:
                add(ASK, "host.broker", "Исполнение на хосте вне песочницы: нужно одобрение владельца; каждое выполнение пишется в аудит", approver="owner", grantable=False)
            return self._finish(request, ctx, reasons, effect_of, level)

        # 5. Режим сессии (с потолком фреймворка: план и автомат — только строже)
        mode = ctx.mode
        ceiling_mode = str(ceilings.get("mode") or "")
        if ceiling_mode in (MODE_PLAN, MODE_AUTOMATON) and (ctx.mode not in (MODE_PLAN, MODE_AUTOMATON) or (ceiling_mode == MODE_PLAN and ctx.mode == MODE_AUTOMATON)):
            mode = ceiling_mode
        if mode == MODE_PLAN and EFFECT_ORDER.get(effect_of, 0) > EFFECT_ORDER[Effect.READ]:
            add(DENY, "plan.mode", "В режиме «план» правки и команды запрещены политикой (FR-CORE-015)", next_step="Предложите план на одобрение человека; режим сессии меняет человек")
        if mode == MODE_AUTOMATON:
            add(DENY, "automaton.no-tools", "Эталонный диалоговый автомат работает без инструментов (FR-UI-011)")
        if any(r["effect"] == DENY for r in reasons):
            return self._finish(request, ctx, reasons, effect_of, level)

        # 6. Песочница (I-02); потолок изоляции от фреймворка — только строже
        isolation = ctx.isolation
        ceiling_isolation = str(ceilings.get("isolation") or ceilings.get("sandbox") or "")
        if ceiling_isolation in ISOLATION_STRICTNESS and ISOLATION_STRICTNESS[ceiling_isolation] < ISOLATION_STRICTNESS.get(ctx.isolation, len(ISOLATION_STRICTNESS)):
            isolation = ceiling_isolation
            add(ALLOW, "ceiling.isolation", f"Потолок фреймворка: изоляция «{isolation}» — строже, чем у песочницы (I-09)")
        if isolation == READ_ONLY and effect_of != Effect.READ:
            add(DENY, "sandbox.read-only", "Профиль изоляции read-only: запись запрещена (FR-SBX-002)")
        elif request.sandbox_required:
            if ctx.sandbox_level == NONE:
                if ctx.sandbox_available:
                    add(ALLOW, "sandbox.disabled-by-owner", "Песочница отключена владельцем для отладки (FR-SBX-006): предупреждение в журнале и запись в аудите", warning=True)
                else:
                    add(DENY, "sandbox.unavailable", "Песочница недоступна: команда не выполняется (fail-closed, I-02)", next_step="Запустите Docker Desktop / WSL2 или включите режим «ВМ»")
            elif not ctx.sandbox_available:
                add(DENY, "sandbox.unavailable", "Песочница недоступна: команда не выполняется (fail-closed, I-02)", next_step="Запустите Docker Desktop / WSL2 или включите режим «ВМ»")
            elif isolation == FULL and effect_of != Effect.READ:
                add(ASK, "sandbox.full", "Профиль изоляции full: песочница не ограничивает запись, нужно подтверждение человека (FR-SBX-002)")
        elif isolation == FULL and effect_of != Effect.READ:
            add(ASK, "sandbox.full", "Профиль изоляции full: песочница не ограничивает запись, нужно подтверждение человека (FR-SBX-002)")
        if any(r["effect"] == DENY for r in reasons):
            return self._finish(request, ctx, reasons, effect_of, level)

        # 7. ask / allow правил с потолками
        rule_effect, winner, ceiling_rule = resolve_effect([r for r in matched if not r.host_tool])
        if winner is not None:
            add(winner.effect, f"rule.{winner.effect}", f"Правило {_rule_title(winner)}: {describe(winner)}", rule=winner, source=winner.source)
        if ceiling_rule is not None and STRICTNESS[ceiling_rule.effect] > STRICTNESS[winner.effect if winner else ALLOW]:
            add(ceiling_rule.effect, "rule.ceiling", f"Потолок правилом {_rule_title(ceiling_rule)}: нижние области только ужесточают (I-09)", rule=ceiling_rule, source=ceiling_rule.source)

        # 8. Класс риска
        if effect_of == Effect.DESTROY or request.risk_class == RiskClass.IRREVERSIBLE:
            add(ASK, "risk.destroy", "Эффект «уничтожение»: необратимые действия всегда согласуются с человеком (FR-ROLE-018)", grantable=False)
        elif winner is None or winner.effect != ALLOW:  # явное «разрешено» важнее общего порога; destroy — выше
            threshold = "never" if ctx.mode == MODE_AUTO else self.config.confirm_above
            ceiling_threshold = str(ceilings.get("confirm_above") or "")
            if ceiling_threshold in THRESHOLD_STRICTNESS and THRESHOLD_STRICTNESS[ceiling_threshold] > THRESHOLD_STRICTNESS.get(threshold, 0):
                threshold = ceiling_threshold  # потолок фреймворка: спрашивать чаще
            if ceilings.get("approval") == "ask-risky" and THRESHOLD_STRICTNESS.get(threshold, 0) > THRESHOLD_STRICTNESS["medium"] and ctx.mode != MODE_AUTO:
                threshold = "medium"
            if confirm_required(level, threshold, unknown_confirm=self.config.unknown_confirm):
                add(ASK, "risk.level", f"Класс риска {LEVEL_NAMES.get(level, 'unknown')} выше порога «{threshold}»: нужно подтверждение человека (FR-ROLE-014)")

        # 9. Разрешение «на сессию» — ответ человека на тот же вопрос: заменяет снимаемые основания ask
        final = stricter(*(r["effect"] for r in reasons))
        grantable = all(r.get("grantable", True) for r in reasons if r["effect"] == ASK)
        via_grant, grantor = False, None
        if final == ASK and grantable and self.grants is not None and ctx.session_id:
            found = self.grants.matches(ctx.session_id, request.tool, request.matcher_key())
            if found is not None and found.kind == "human":
                reasons = [r for r in reasons if r["effect"] != ASK]
                add(ALLOW, "grant.session", "Разрешено человеком «на сессию» для этого инструмента и действия (FR-UI-005)", grantor=found.to_dict())
                via_grant, grantor = True, found
        decision = self._finish(request, ctx, reasons, effect_of, level)
        decision.via_grant = via_grant
        decision.granted_by = {"kind": grantor.kind, "id": grantor.id, "name": grantor.name} if grantor else None
        return decision

    # --- судья (FR-ROLE-012, FR-ROLE-013) ----------------------------------------------------------------------
    async def review(self, request: PolicyRequest, decision: PolicyDecision, ctx: PolicyContext) -> PolicyDecision:
        """Пропустить вопрос через судью. «Нет ответа» и ошибка — вопрос остаётся (гейт падает закрыто).
        shadow — только журнал вердиктов; active — уверенное «можно» снимает вопрос для удерживаемого действия."""
        mode = self.config.judge
        if mode == "off" or self.judge is None or decision.effect != ASK:
            return decision
        if not decision.grantable or not self.contained(request, ctx):
            return decision  # необратимое и наружное — всегда человек
        started = time.monotonic()
        verdict: dict[str, Any] | None = None
        error: str | None = None
        try:
            verdict = await asyncio.wait_for(self.judge.review(request, decision, ctx), timeout=max(1.0, self.config.judge_timeout_s))
            if verdict is not None:
                verdict = {
                    "allowed": bool(verdict.get("allowed")),
                    "confidence": max(0.0, min(1.0, float(verdict.get("confidence") or 0))),
                    "summary": str(verdict.get("summary") or "")[:500],
                    **({"model": verdict["model"]} if verdict.get("model") else {}),
                }
        except asyncio.TimeoutError:
            error = "таймаут судьи"
        except Exception as exc:  # noqa: BLE001 - ошибка судьи не отменяет детерминированное решение
            error = f"{type(exc).__name__}: {exc}"
            log.warning("Судья недоступен", error=error, tool=request.tool)
        latency_ms = int((time.monotonic() - started) * 1000)
        if self.ledger is not None:
            self.ledger.record(
                "policy.judge",
                mode,
                "model:judge",
                state={"tool": request.tool, "args": request.args, "effect": decision.action_effect, "risk_level": decision.risk_level},
                questions={"reasons": [r.get("code") for r in decision.reasons]},
                answer=verdict,
                action=decision.effect,
                baseline="ask",
                outcome=None,
                latency_ms=latency_ms,
                trace_id=ctx.trace_id,
                run_id=ctx.run_id,
                task_id=ctx.task_id,
                model=str((verdict or {}).get("model") or ""),
            )
        if verdict is None:
            decision.judge = {"error": error or "нет ответа"}
            return decision
        decision.judge = {**verdict, "mode": mode}
        if mode == "active" and verdict["allowed"] and verdict["confidence"] >= self.config.judge_threshold:
            decision.effect = ALLOW
            decision.reasons.insert(0, {"effect": ALLOW, "code": "judge.approved", "text": f"Судья согласовал без вопроса: {verdict['summary']} (уверенность {verdict['confidence']:.2f})"})
        return decision

    def contained(self, request: PolicyRequest, ctx: PolicyContext) -> bool:
        """Действие полностью удерживается границей: ядром (свои файловые инструменты с проверкой путей) или песочницей."""
        if request.risk_class in (RiskClass.EXTERNAL, RiskClass.IRREVERSIBLE) or request.host:
            return False
        effect = request.aspects.effect or Effect.READ
        if effect == Effect.DESTROY:
            return False
        if not request.sandbox_required:
            return True
        return ctx.sandbox_available and ctx.sandbox_level not in (NONE, VM) and ctx.isolation != FULL

    # --- внутреннее ---------------------------------------------------------------------------------------------
    def rules(self, ctx: PolicyContext) -> Sequence[PermissionRule]:
        if ctx.rules is not None:
            return ctx.rules
        return self.rules_provider(ctx.session_id) if self.rules_provider is not None else ()

    def _allowed_path(self, raw: str, ctx: PolicyContext) -> bool:
        path = self._absolute(raw, ctx)
        return is_within(path, ctx.workspace) or any(is_within(path, root) for root in ctx.read_roots)

    @staticmethod
    def _absolute(raw: str, ctx: PolicyContext) -> Path:
        path = Path(raw)
        return path if path.is_absolute() else ((ctx.cwd or ctx.workspace) / path)

    def _finish(self, request: PolicyRequest, ctx: PolicyContext, reasons: list[dict[str, Any]], effect_of: str, level: int) -> PolicyDecision:
        if not reasons:
            reasons.append({"effect": ALLOW, "code": "policy.default", "text": "Разрешено политикой по умолчанию: чтение или действие, удерживаемое песочницей"})
        final = stricter(*(r["effect"] for r in reasons))
        ordered = [r for r in reasons if r["effect"] == final] + [r for r in reasons if r["effect"] != final]
        asks = [r for r in ordered if r["effect"] == ASK]
        approver = "owner" if any(r.get("approver") == "owner" for r in asks) else "human"
        grantable = all(r.get("grantable", True) for r in asks)
        return PolicyDecision(
            effect=final,
            reasons=ordered,
            action_effect=effect_of,
            risk_level=level,
            approver=approver,
            grantable=grantable,
            rules_matched=[r["rule"].to_dict() for r in ordered if isinstance(r.get("rule"), PermissionRule)],
        )


def _rule_order(rule: PermissionRule) -> tuple[int, int]:
    return (SCOPE_ORDER.get(rule.scope, 3), -rule.priority)


def _rule_title(rule: PermissionRule) -> str:
    return f"«{rule.title}»" if rule.title else f"{rule.id}"
