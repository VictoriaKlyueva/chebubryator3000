"""Пресеты агентности L0–L5 и контроля C0–C3 (§ 2.3–2.4 анализа, FR-FW-014) и встроенные фреймворки (FR-FW-015)."""

from __future__ import annotations

from typing import Any

AGENCY_PRESETS: dict[str, dict[str, Any]] = {
    "L0": {"title": "автомат: только код", "decisions": {"D1": "code", "D2": "code", "D3": "code", "D4": "code", "D5": "code"}, "decomposition": "none"},
    "L1": {"title": "один шаг «модель»", "decisions": {"D1": "model", "D2": "code", "D3": "code", "D4": "code", "D5": "code"}, "decomposition": "none"},
    "L2": {"title": "конвейер: путь ведёт код, модель отвечает", "decisions": {"D1": "model", "D2": "code", "D3": "code", "D4": "code", "D5": "code"}, "decomposition": "none"},
    "L3": {"title": "L2 + узлы «решение» с решателем-моделью", "decisions": {"D1": "model", "D2": "model", "D3": "code", "D4": "code", "D5": "code"}, "decomposition": "template"},
    "L4": {"title": "шаг «агент»: модель выбирает следующий инструмент в границах стоп-правил", "decisions": {"D1": "model", "D2": "model", "D3": "model", "D4": "code", "D5": "code"}, "decomposition": "template", "subagents": {"max_depth": 0}},
    "L5": {"title": "шаг «агент» с правом порождать шаги", "decisions": {"D1": "model", "D2": "model", "D3": "model", "D4": "model", "D5": "model"}, "decomposition": "model", "subagents": {"max_depth": 2, "max_parallel": 4}},
}

CONTROL_PRESETS: dict[str, dict[str, Any]] = {
    "C0": {"title": "самоотчёт", "verification": "self-report", "permissions": {"approval": "never"}, "requires_terminal_gate": False},
    "C1": {"title": "детерминированный гейт", "verification": "deterministic", "permissions": {"approval": "ask-risky"}, "requires_terminal_gate": True},
    "C2": {"title": "гейт + песочница + бюджеты + стоп-правила", "verification": "deterministic", "permissions": {"sandbox": "workspace-write", "network": "none", "approval": "ask-risky", "confirm_above": "medium"}, "requires_terminal_gate": True},
    "C3": {"title": "независимый проверяющий или человек, разделение обязанностей", "verification": "independent", "permissions": {"sandbox": "workspace-write", "network": "none", "approval": "ask-risky", "confirm_above": "high"}, "requires_terminal_gate": True, "human_gate": True},
}


def apply_preset(manifest: dict[str, Any], *, agency: str | None = None, control: str | None = None) -> dict[str, Any]:
    """Наложить пресеты на манифест: возвращается копия с заполненными «agency» и «control» (явные поля манифеста важнее)."""
    result: dict[str, Any] = {**manifest, "agency": dict(manifest.get("agency") or {}), "control": dict(manifest.get("control") or {})}
    if agency:
        if agency not in AGENCY_PRESETS:
            raise ValueError(f"Неизвестный пресет агентности: {agency}")
        preset = AGENCY_PRESETS[agency]
        result["agency"].setdefault("default_level", agency)
        result["agency"].setdefault("decomposition", preset["decomposition"])
        if "subagents" in preset:
            result["agency"].setdefault("subagents", dict(preset["subagents"]))
        decisions = {**preset["decisions"], **(result["agency"].get("decisions") or {})}
        result["agency"]["decisions"] = decisions
    if control:
        if control not in CONTROL_PRESETS:
            raise ValueError(f"Неизвестный пресет контроля: {control}")
        preset = CONTROL_PRESETS[control]
        result["control"].setdefault("level", control)
        permissions = {**preset["permissions"], **(result["control"].get("permissions") or {})}
        result["control"]["permissions"] = permissions
    return result


def preset_manifest(agency: str, control: str, *, framework_id: str = "", name: str = "") -> dict[str, Any]:
    """Манифест «только пресеты» — шаблон правил, на который можно накладывать содержимое (FR-FW-014)."""
    base: dict[str, Any] = {"id": framework_id or f"preset-{agency.lower()}-{control.lower()}", "name": name or f"Пресет {agency} × {control}", "version": "1.0.0", "description": f"Пресет агентности {agency} и контроля {control}"}
    return apply_preset(base, agency=agency, control=control)


# --- встроенные фреймворки ------------------------------------------------------------------------------------------


def _classic() -> dict[str, Any]:
    """Пустой фреймворк: поведение классического харнесса (FR-FW-003, FR-FLOW-009)."""
    return {
        "id": "classic-agent",
        "name": "Классический агент",
        "version": "1.0.0",
        "description": "Пустой фреймворк: всё, что не задано, решает модель — один шаг «агент» с инструментами по профилю.",
        "allowed_scopes": ["system", "project", "session"],
    }


def _gitflow() -> dict[str, Any]:
    """Строгий GitFlow: работа через feature-ветки, тесты, ревью человеком и слияние только после одобрения."""
    return {
        "id": "strict-gitflow",
        "name": "Строгий GitFlow",
        "version": "1.1.0",  # 1.1.0 — параметр установки «число обязательных ревьюеров»; содержимое пресета меняется только с версией
        "description": "Изменения проходят через feature-ветку: реализация агентом, тесты, независимое ревью, одобрение человеком, слияние через аутбокс.",
        "allowed_scopes": ["project", "session"],
        "parameters": {
            "test_command": {"type": "string", "default": "pytest -q", "description": "Команда тестов проекта"},
            "main_branch": {"type": "string", "default": "main"},
            "required_reviewers": {"type": "integer", "default": 1, "min": 1, "max": 10, "description": "Сколько разных людей должны одобрить изменение перед слиянием"},
        },
        "agency": {"default_level": "L4", "decomposition": "template", "subagents": {"max_depth": 0}},
        "control": {
            "level": "C3",
            "permissions": {"sandbox": "workspace-write", "network": "none", "approval": "ask-risky", "confirm_above": "medium"},
            "budgets": {"tokens_per_task": 2_000_000, "steps_per_run": 200},
            "stop_rules": {"identical_calls": {"nudge": 3, "stop": 6}, "failed_gates": 3},
        },
        "resources": {"connectors": ["github"], "tools": {"deny": ["agent"]}},
        "roles": {
            "engineer": {"principal": "agent", "description": "Пишет изменение в feature-ветке", "may": ["implement"]},
            "reviewer": {"principal": "human", "description": "Ревью и одобрение изменения", "may": ["review", "approve"], "separation_from": ["engineer"]},
            "integrator": {"principal": "human", "description": "Слияние в основную ветку", "may": ["merge"]},  # роли команды — правилами фреймворка: интегратор, ревьюер, защита основных веток (FR-TEAM-006)
        },
        "task_kinds": {
            "feature": {"title": "Функциональность", "procedure": "gitflow", "agency": "L4", "control": "C3", "assign": {"implement": "engineer", "approve": "reviewer"}},
            "bugfix": {"title": "Исправление", "procedure": "gitflow", "agency": "L4", "control": "C3", "assign": {"implement": "engineer", "approve": "reviewer"}},
        },
        "validators": {
            "tests": {"type": "command", "run": "${test_command}", "ok_exit": 0, "timeout": 600},
            "branch_not_main": {"type": "command", "run": "git branch --show-current", "ok_exit": 0, "report": "text"},
        },
        "procedures": {
            "gitflow": {
                "inputs": ["goal"],
                "nodes": {
                    "branch": {"kind": "step", "executor": "code", "title": "Создать feature-ветку", "action": "git.branch", "rollback_on_error": True},
                    "implement": {"kind": "step", "executor": "agent", "role": "engineer", "prompt": "Реализуй задачу в текущей ветке. Не коммить в основную ветку и не отправляй наружу."},
                    "tests": {"kind": "gate", "validator": "tests", "retry_to": "implement", "retry": 3},
                    "approve": {"kind": "hitl", "request": "approval", "role": "reviewer", "approvals": "${required_reviewers}", "title": "Ревью и одобрение изменения", "terminal": True},
                    "open_pr": {"kind": "step", "executor": "code", "title": "Открыть pull request", "action": "github.open_pr", "uses": "connector.github", "via": "outbox"},
                    "merge": {"kind": "step", "executor": "code", "title": "Слить после одобрения", "action": "github.merge_pr", "uses": "connector.github", "via": "outbox"},
                },
                "edges": [
                    {"from": "branch", "to": "implement"},
                    {"from": "implement", "to": "tests"},
                    {"from": "tests", "to": "approve", "when": "passed"},
                    {"from": "tests", "to": "implement", "when": "failed"},
                    {"from": "approve", "to": "open_pr", "when": "approved"},
                    {"from": "approve", "to": "implement", "when": "rejected"},
                    {"from": "open_pr", "to": "merge"},
                ],
            }
        },
        "rules": [
            {"kind": "instruction", "scope": "task_kind", "for": ["feature", "bugfix"], "text": "Работа идёт в feature-ветке; основная ветка защищена. Коммиты — с описанием что и зачем."},
            {"kind": "permission", "effect": "deny", "title": "Прямая запись в основную ветку", "tools": ["shell"], "match": ["git push origin main*", "git push origin master*", "git checkout main*", "git checkout master*", "git switch main*", "git switch master*"], "except_steps": []},
            {"kind": "permission", "effect": "deny", "title": "Слияние и публикация — только человеком", "tools": ["shell"], "match": ["git merge*", "gh pr merge*", "git push* --force*", "git push -f*"]},
            {"kind": "gate", "at": "merge", "require": "human", "passed_before": "approve"},
            {"kind": "limit", "scope": "project", "money_per_day": 50},
        ],
    }


def _assistant() -> dict[str, Any]:
    """Личный ассистент: разговор и поручения без кода, с памятью и бережными правами."""
    return {
        "id": "personal-assistant",
        "name": "Личный ассистент",
        "version": "1.0.0",
        "description": "Режим сессии для повседневных дел: краткие ответы, память о предпочтениях, никаких команд в песочнице без необходимости.",
        "allowed_scopes": ["system", "session"],
        "agency": {"default_level": "L4", "decomposition": "none", "subagents": {"max_depth": 0}},
        "control": {
            "level": "C2",
            "permissions": {"mode": "default", "sandbox": "read-only", "network": "allowlist", "approval": "ask-risky", "confirm_above": "low"},
            "budgets": {"money_per_day": 5},
        },
        "resources": {"tools": {"deny": ["agent", "fs_patch"]}},
        "rules": [
            {"kind": "instruction", "text": "Ты личный ассистент владельца: отвечай кратко и по-русски, спрашивай уточнение вместо догадки, запоминай устойчивые предпочтения через memory_save."},
            {"kind": "permission", "effect": "deny", "title": "Ассистент не меняет файлы проектов", "tools": ["fs_write", "fs_edit", "fs_patch", "shell"]},
        ],
    }


def _automaton() -> dict[str, Any]:
    """Эталонный диалоговый автомат: без инструментов, по таблице реплик (FR-UI-011)."""
    return {
        "id": "reference-automaton",
        "name": "Эталонный диалоговый автомат",
        "version": "1.0.0",
        "description": "Воспроизводит эталонный диалог поверки: без инструментов и без доступа к проекту; режим сессии — «автомат».",
        "allowed_scopes": ["session"],
        "agency": {"default_level": "L0", "decomposition": "none"},
        "control": {"level": "C1", "permissions": {"mode": "automaton", "sandbox": "read-only", "network": "none"}},
        "resources": {"tools": {"allow": []}},
    }


BUILTINS: dict[str, dict[str, Any]] = {
    "classic-agent": _classic,
    "strict-gitflow": _gitflow,
    "personal-assistant": _assistant,
    "reference-automaton": _automaton,
}


def builtin_manifests() -> dict[str, dict[str, Any]]:
    return {name: factory() for name, factory in BUILTINS.items()}


__all__ = ["AGENCY_PRESETS", "BUILTINS", "CONTROL_PRESETS", "apply_preset", "builtin_manifests", "preset_manifest"]
