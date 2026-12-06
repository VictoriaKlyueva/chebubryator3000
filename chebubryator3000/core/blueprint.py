"""Готовность окружения (FR-CORE-023, ADR-0022): blueprint проекта и smoke-тест до работы агента.

Blueprint — ``.chebubryator3000/blueprint.yaml`` в корне проекта (или ``blueprint.yaml``): детерминированное описание окружения.

    initialize: echo ready > .venv/ok.txt          # идемпотентная подготовка; выполняется один раз на проект и команду
    verify: cat .venv/ok.txt                       # smoke-тест: должен закончиться с кодом 0
    maintenance: python -m pip install -U -e .     # обновление зависимостей — по команде человека
    repair: [rm -rf .venv, initialize]             # ограниченный ремонт после падения verify: не больше двух шагов
    knowledge: [docs/architecture.md]              # документы, грузимые в контекст агента; не исполняются
    smoke_on: task                                 # task | session | manual — когда проверять готовность

Порядок для каждой задачи: initialize (с кэшем по команде и проекту) → verify → только затем работа агента. Падение
verify — задача не начинается: агент не успел поменять ни одного файла; допускается ограниченный ремонт (шаги
``repair``) и повторная проверка, итог — в журнал и в уведомление человеку. Blueprint исполняется только в доверенной
папке: это команды проекта, которые ядро запускает само (как AGENTS.md и хуки проекта).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.jsonutil import stable_hash
from chebubryator3000.core.telemetry import get_logger
from chebubryator3000.core.timeutil import now

log = get_logger("blueprint")

NAMES = (".chebubryator3000/blueprint.yaml", ".chebubryator3000/blueprint.yml", "blueprint.yaml", "blueprint.yml", "chebubryator3000.yaml")
SMOKE_ON: tuple[str, ...] = ("task", "session", "manual")
MAX_REPAIRS = 2
KNOWLEDGE_FILE_LIMIT = 16_000
KNOWLEDGE_TOTAL_LIMIT = 32_000
OUTPUT_LIMIT = 800
DEFAULT_TIMEOUT_S = 600.0


class BlueprintError(Chebubryator3000Error):
    """Blueprint составлен неверно."""

    code = "blueprint.error"


@dataclass(slots=True)
class Blueprint:
    initialize: str = ""
    verify: str = ""
    maintenance: str = ""
    repair: list[str] = field(default_factory=list)
    knowledge: list[str] = field(default_factory=list)
    smoke_on: str = "task"
    timeout_s: float = DEFAULT_TIMEOUT_S
    source: str = ""

    @property
    def smoke_enabled(self) -> bool:
        return bool(self.verify) and self.smoke_on != "manual"

    @property
    def key(self) -> str:
        """Что меняет смысл проверок: команды и их порядок (сменились — кэш initialize и «проверено» сбрасываются)."""
        return stable_hash([self.initialize, self.verify, self.repair], length=12)

    def to_dict(self) -> dict[str, Any]:
        return {"initialize": self.initialize, "verify": self.verify, "maintenance": self.maintenance, "repair": list(self.repair), "knowledge": list(self.knowledge), "smoke_on": self.smoke_on, "timeout_s": self.timeout_s, "source": self.source}


@dataclass(slots=True)
class Step:
    stage: str  # initialize | verify | repair | maintenance
    command: str
    ok: bool
    exit_code: int | None
    seconds: float
    output: str

    def to_dict(self) -> dict[str, Any]:
        return {"stage": self.stage, "command": self.command, "ok": self.ok, "exit_code": self.exit_code, "seconds": round(self.seconds, 3), "output": self.output}


@dataclass(slots=True)
class Readiness:
    ok: bool
    steps: list[Step]
    message: str
    initialized_from_cache: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "steps": [step.to_dict() for step in self.steps], "message": self.message, "initialized_from_cache": self.initialized_from_cache}


def blueprint_from_dict(data: dict[str, Any], *, source: str = "") -> Blueprint:
    """Словарь из YAML → blueprint с проверкой: известные поля, smoke_on из списка."""
    if not isinstance(data, dict):
        raise BlueprintError("Blueprint должен быть отображением", code="blueprint.shape")
    unknown = sorted(set(data) - {"initialize", "verify", "maintenance", "repair", "knowledge", "smoke_on", "timeout_s"})
    if unknown:
        raise BlueprintError(f"В blueprint неизвестные поля: {', '.join(unknown)}", code="blueprint.field")
    smoke_on = str(data.get("smoke_on") or "task")
    if smoke_on not in SMOKE_ON:
        raise BlueprintError(f"smoke_on «{smoke_on}» неизвестен: {', '.join(SMOKE_ON)}", code="blueprint.smoke_on")

    def lines(value: Any, what: str) -> list[str]:
        items = value if isinstance(value, list) else ([value] if isinstance(value, str) and value.strip() else [])
        if any(not isinstance(item, str) for item in items):
            raise BlueprintError(f"Поле «{what}» — команда или список команд", code="blueprint.field")
        return [item.strip() for item in items if item.strip()]

    return Blueprint(
        initialize=str(data.get("initialize") or "").strip(),
        verify=str(data.get("verify") or "").strip(),
        maintenance=str(data.get("maintenance") or "").strip(),
        repair=lines(data.get("repair"), "repair"),
        knowledge=lines(data.get("knowledge"), "knowledge"),
        smoke_on=smoke_on,
        timeout_s=float(data.get("timeout_s") or DEFAULT_TIMEOUT_S),
        source=source,
    )


def find_blueprint(root: Path | str) -> Path | None:
    """Файл blueprint в корне проекта — первый из возможных имён."""
    for name in NAMES:
        path = Path(root) / name
        if path.is_file():
            return path
    return None


def load_blueprint(root: Path | str) -> Blueprint | None:
    path = find_blueprint(root)
    if path is None:
        return None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise BlueprintError(f"Не прочитать blueprint {path}: {exc}", code="blueprint.read") from exc
    return blueprint_from_dict(data or {}, source=str(path))


class ReadinessService:
    def __init__(self, core: Any) -> None:
        self.core = core

    def blueprint(self, root: Path | str) -> Blueprint | None:
        """Blueprint проекта или ``None``; испорченный файл — предупреждение, а не падение ядра."""
        try:
            return load_blueprint(root)
        except BlueprintError as exc:
            log.warning("Blueprint не прочитать", root=str(root), error=str(exc))
            return None

    # --- проверка готовности ------------------------------------------------------------------------------------------
    async def check(self, root: Path | str, ctx: Any, *, blueprint: Blueprint | None = None, repair: bool = True) -> Readiness:
        """initialize (с кэшем) → verify; при падении — ремонт не длиннее ``MAX_REPAIRS`` шагов и повторная проверка."""
        root = Path(root)
        plan = blueprint or self.blueprint(root)
        if plan is None:
            return Readiness(True, [], "У проекта нет blueprint: проверка не нужна")
        steps: list[Step] = []
        cached = False
        if plan.initialize:
            cached = self._initialized(root, plan)
            if not cached:
                step = await self._run(plan.initialize, root, ctx, "initialize", plan.timeout_s)
                steps.append(step)
                if not step.ok:
                    return Readiness(False, steps, f"Подготовка окружения не удалась: «{plan.initialize}» — {step.output or 'код ' + str(step.exit_code)}")
                self._mark_initialized(root, plan)
        if not plan.verify:
            return Readiness(not steps or steps[-1].ok, steps, "Окружение подготовлено", cached)
        step = await self._run(plan.verify, root, ctx, "verify", plan.timeout_s)
        steps.append(step)
        if not step.ok and repair and plan.repair:
            for command in plan.repair[:MAX_REPAIRS]:
                steps.append(await self._run(command, root, ctx, "repair", plan.timeout_s))
            step = await self._run(plan.verify, root, ctx, "verify", plan.timeout_s)
            steps.append(step)
        if step.ok:
            return Readiness(True, steps, "Окружение готово: smoke-тест пройден", cached)
        repairs = sum(1 for item in steps if item.stage == "repair")
        return Readiness(False, steps, f"Smoke-тест «{plan.verify}» не пройден (код {step.exit_code})" + (f", ремонт ({repairs} шаг(ов)) не помог" if repairs else "") + (f": {step.output}" if step.output else ""), cached)

    async def maintain(self, root: Path | str, ctx: Any) -> Step:
        """Обновить окружение командой ``maintenance`` и снова его проверить — по команде человека."""
        plan = self.blueprint(root)
        if plan is None or not plan.maintenance:
            raise BlueprintError("В blueprint проекта нет команды maintenance", code="blueprint.maintenance")
        self._forget(Path(root), plan)
        return await self._run(plan.maintenance, Path(root), ctx, "maintenance", plan.timeout_s)

    async def _run(self, command: str, root: Path, ctx: Any, stage: str, timeout_s: float) -> Step:
        """Команда blueprint — в песочнице, в корне проекта; типизированный выход (код, вывод, время)."""
        started = now()
        sandbox = self.core.sandbox
        try:
            outcome = await sandbox.execute(sandbox.request(command, cwd=root, step=f"blueprint.{stage}", label=f"blueprint:{stage}", timeout_s=timeout_s), ctx)
        except Chebubryator3000Error as exc:
            return Step(stage, command, False, None, now() - started, str(exc)[:OUTPUT_LIMIT])
        output = (outcome.stderr or outcome.stdout or "").strip()[-OUTPUT_LIMIT:]
        if outcome.timed_out:
            output = f"дольше {timeout_s:.0f} с. {output}".strip()
        return Step(stage, command, outcome.ok, outcome.exit_code, now() - started, output)

    # --- память о проверках (ключ-значение ядра) -----------------------------------------------------------------------
    def _initialized(self, root: Path, plan: Blueprint) -> bool:
        return bool(self.core.db.get_setting(self._key("init", root, plan)))

    def _mark_initialized(self, root: Path, plan: Blueprint) -> None:
        self.core.db.set_setting(self._key("init", root, plan), str(now()))

    def checked(self, scope: str, root: Path, plan: Blueprint) -> bool:
        """Готовность уже подтверждена для этой задачи (сессии) с теми же командами."""
        return bool(self.core.db.get_setting(self._key(f"check:{scope}", root, plan)))

    def mark_checked(self, scope: str, root: Path, plan: Blueprint, ready: Readiness) -> None:
        if ready.ok:
            self.core.db.set_setting(self._key(f"check:{scope}", root, plan), str(now()))

    def _forget(self, root: Path, plan: Blueprint) -> None:
        self.core.db.execute("DELETE FROM settings WHERE key = ?", (self._key("init", root, plan),))

    def _key(self, what: str, root: Path, plan: Blueprint) -> str:
        return f"blueprint:{what}:{stable_hash([str(Path(root).resolve()), plan.key], length=12)}"

    # --- знания -------------------------------------------------------------------------------------------------------
    def knowledge(self, root: Path | str, plan: Blueprint) -> list[tuple[str, str]]:
        """Документы ``knowledge`` — текстом для контекста агента (не исполняются), с общим пределом размера."""
        root = Path(root)
        found: list[tuple[str, str]] = []
        total = 0
        for name in plan.knowledge:
            path = (root / name).resolve()
            if not path.is_relative_to(root.resolve()) or not path.is_file():
                log.warning("Документ blueprint не найден или вне проекта", knowledge=name, root=str(root))
                continue
            text = path.read_text(encoding="utf-8", errors="replace")[:KNOWLEDGE_FILE_LIMIT]
            if total + len(text) > KNOWLEDGE_TOTAL_LIMIT:
                break
            total += len(text)
            found.append((name, text))
        return found


__all__ = ["KNOWLEDGE_FILE_LIMIT", "MAX_REPAIRS", "NAMES", "SMOKE_ON", "Blueprint", "BlueprintError", "Readiness", "ReadinessService", "Step", "blueprint_from_dict", "find_blueprint", "load_blueprint"]
