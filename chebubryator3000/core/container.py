"""Корень композиции: ``CoreServices`` собирает службы ядра и связывает их (ADR-0002, ADR-0014).

Один объект на процесс ядра: хранилище, журнал, аудит, идентичность, задачи, сессии, взаимодействия, шлюз и бюджеты,
политика и правила, реестр инструментов, песочница, контекст и компилятор промпта, точки решений, навыки, память,
фреймворки, цикл агента и оркестрация задач. Он же — «мешок служб» для инструментов (``ctx.services``). CLI, веб и
headless работают через него как тонкие клиенты.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chebubryator3000.core.agent.loop import AgentLoop
from chebubryator3000.core.agent.support import AGENT_KEY, AGENT_NAME
from chebubryator3000.core.agent.support import rules_text
from chebubryator3000.core.agent.tools import ProgressTool, SubagentTool, ToolSearchTool
from chebubryator3000.core.automaton import Automaton, load_automaton
from chebubryator3000.core.blueprint import ReadinessService
from chebubryator3000.core.calendar import CalendarService, calendar_tools
from chebubryator3000.core.config import BudgetLimits, CoreConfig
from chebubryator3000.core.conversation import ConversationService
from chebubryator3000.core.connectors import ConnectorRegistry, NotifyConnector
from chebubryator3000.core.connectors.channels import ChannelDelivery
from chebubryator3000.core.context.agents import AgentsChain, load_chain
from chebubryator3000.core.context.compaction import ContextManager
from chebubryator3000.core.context.picker import SectionPicker
from chebubryator3000.core.context.prompt import SystemPromptCompiler, describe_environment
from chebubryator3000.core.context.skills import SkillIndex, SkillTool, project_skill_roots
from chebubryator3000.core.decisions import HUMAN, DecisionLedger, DecisionRegistry
from chebubryator3000.core.errors import Chebubryator3000Error
from chebubryator3000.core.events import SYSTEM_ACTOR, Actor, EventBus, EventLog
from chebubryator3000.core.evals import EvalService
from chebubryator3000.core.learning import LearningService
from chebubryator3000.core.explain import ExplanationService
from chebubryator3000.core.frameworks import FrameworkRegistry
from chebubryator3000.core.frameworks.presets import builtin_manifests
from chebubryator3000.core.gates import GateRunner
from chebubryator3000.core.gateway import BudgetManager, GatewayClient, ModelCatalog, ToolSpec, UsageService
from chebubryator3000.core.gateway.keys import ProviderKeys
from chebubryator3000.core.hooks import HookService
from chebubryator3000.core.http import Http
from chebubryator3000.core.identity import IdentityService, ProjectService, RoleService
from chebubryator3000.core.interactions import InteractionService
from chebubryator3000.core.memory import OFF, MemoryScope, MemoryService
from chebubryator3000.core.mcp import McpService
from chebubryator3000.core.notifications import NotificationService
from chebubryator3000.core.orchestration import GATED_TOOLS, Orchestrator
from chebubryator3000.core.outbox import OutboxService, register_outbox_actions
from chebubryator3000.core.paths import Home
from chebubryator3000.core.plugins import PluginService
from chebubryator3000.core.policy.engine import PolicyEngine
from chebubryator3000.core.policy.judge import ModelJudge
from chebubryator3000.core.policy.matcher import name_matches
from chebubryator3000.core.policy.model import MODE_LEVEL, PermissionRule
from chebubryator3000.core.policy.rules import RuleStore, config_rules
from chebubryator3000.core.profiles import ProfileService, parse_profile
from chebubryator3000.core.procedures import OpenSpecService, ProcedureEngine, register_openspec_actions
from chebubryator3000.core.runs import RunService
from chebubryator3000.core.sandbox import Runtime, SandboxService
from chebubryator3000.core.scheduler import SCHEDULER_TOOLS, SchedulerService
from chebubryator3000.core.secrets import SecretStore
from chebubryator3000.core.sessions import SessionService
from chebubryator3000.core.tasks import FREE_REQUEST, TaskService
from chebubryator3000.core.telemetry import get_logger
from chebubryator3000.core.telemetry.audit import AuditLog
from chebubryator3000.core.telemetry.traces import InMemoryExporter, OtlpHttpExporter, Tracer
from chebubryator3000.core.tools.ask import AskUser, Plan
from chebubryator3000.core.tools.code import Code
from chebubryator3000.core.tools.fs import FsEdit, FsPatch, FsRead, FsWrite
from chebubryator3000.core.tools.host import HostShell
from chebubryator3000.core.tools.orchestrate import orchestration_tools
from chebubryator3000.core.tools.memory import MEMORY_TOOLS
from chebubryator3000.core.tools.repo import repo_tools
from chebubryator3000.core.tools.registry import ToolRegistry
from chebubryator3000.core.tools.search import Glob, Grep
from chebubryator3000.core.tools.shell import Shell, ShellOutput
from chebubryator3000.core.tools.tree import FsTree
from chebubryator3000.core.tools.web import WebFetch, WebSearch
from chebubryator3000.core.triggers import TriggerService
from chebubryator3000.core.workspace import WorkspaceService

log = get_logger("core")

ISOLATION_STRICTNESS: dict[str, int] = {"read-only": 0, "workspace-write": 1, "full": 2}
THRESHOLD_STRICTNESS: dict[str, int] = {"low": 0, "medium": 1, "high": 2, "never": 3}
LIMIT_FIELDS: dict[str, tuple[str, str]] = {
    "tokens_per_task": ("tokens", ""), "tokens_per_day": ("tokens", "day"), "money_per_task": ("money", ""), "money_per_change": ("money", ""), "money_per_day": ("money", "day"), "steps_per_run": ("steps", ""),
}


@dataclass(slots=True)
class CoreServices:
    config: CoreConfig
    home: Home
    catalog: ModelCatalog
    tracer: Tracer
    db: Any
    bus: EventBus
    events: EventLog
    audit: AuditLog
    identity: IdentityService
    projects: ProjectService
    roles: RoleService
    runs: RunService
    tasks: TaskService
    sessions: SessionService
    interactions: InteractionService
    notifications: NotificationService
    ledger: DecisionLedger
    decisions: DecisionRegistry
    usage: UsageService
    budgets: BudgetManager
    gateway: GatewayClient
    policy: PolicyEngine
    rule_store: RuleStore
    registry: ToolRegistry
    sandbox: SandboxService
    gates: GateRunner
    compiler: SystemPromptCompiler
    context: ContextManager
    skills: SkillIndex
    memory: Any = None  # долговременная память (FR-MEM); None — выключена владельцем
    frameworks: Any = None  # реестр фреймворков (FR-FW)
    profiles: Any = None  # профили агентов (FR-ROLE-011, FR-EXT-009)
    loop: AgentLoop | None = None
    hooks: Any = None  # хуки событий: контракт PreToolUse/Stop… и декларативные хуки фреймворков (FR-EXT-005, FR-FW-020)
    channels: Any = None  # доставка уведомлений во внешние каналы: Telegram, e-mail, Matrix (FR-UI-009)
    mcp: Any = None  # MCP-серверы: подключение и инструменты (FR-EXT-002, FR-EXT-003)
    plugins: Any = None  # расширения: навыки, серверы, хуки, профили и фреймворки одним бандлом (FR-EXT-006)
    scheduler: Any = None  # планировщик: cron и разовые запуски задач и напоминаний (FR-TASK-008, FR-AST-002)
    calendar: Any = None  # календари: личный, Google/CalDAV и подписки — только чтение (FR-AST-003, FR-AST-004)
    triggers: Any = None  # входящие события внешних систем: вебхуки и опрос → задачи (FR-AST-005, FR-TEAM-011)
    conversation: Any = None  # откат и ветвление разговора без потери журнала (FR-CORE-030)
    explain: Any = None  # объяснение хода человеческим языком: /why, правила с источниками, уровень агентности (FR-UI-016)
    evals: Any = None  # оценка: наборы, прогоны, отчёты с интервалами, основание сдвига границы (ADR-0025)
    learning: Any = None  # цикл улучшения: навыки из трасс, правки с оценкой на контрольной части (FR-MEM-011, FR-FW-023)
    readiness: Any = None  # готовность окружения: blueprint проекта, initialize, smoke-тест до работы агента (ADR-0022)
    workspace: Any = None  # рабочая область: адаптеры git/file, снимки, блокировки (ADR-0009)
    openspec: Any = None  # OpenSpec: спецификации и задачи как файлы репозитория (ADR-0024)
    procedures: Any = None  # движок процедур (FR-FLOW)
    orchestration: Any = None  # оркестрация задач: режимы декомпозиции, подзадачи, назначение, ожидание (FR-FLOW-006, FR-FLOW-010)
    secrets: Any = None  # хранилище секретов коннекторов — на хосте (FR-ROLE-010, I-17)
    connectors: Any = None  # коннекторы: GitHub, Jira, Confluence, уведомления (FR-FW-021)
    outbox: Any = None  # аутбокс внешних записей (ADR-0023, FR-TEAM-009)
    lint_command: str | None = None
    gateway_keys: Any = None  # записи ``.env`` шлюза в памяти процесса: наружу — только имена, значения — лишь в заголовок запроса (I-01, FR-LLM-014)
    gateway_process: Any = None  # процесс LiteLLM Proxy, поднятый ядром (режим ``litellm``, FR-LLM-001); в прямом режиме — None
    gateway_note: str = ""  # что вышло с автозапуском LiteLLM: пояснение для интерфейса и диагностики
    restart_hook: Any = None  # перезапуск ядра по команде из интерфейса (FR-UI-020); ставит CoreService
    shutdown_hook: Any = None  # остановка ядра по команде из интерфейса; ставит CoreService
    endpoint: Any = field(default_factory=dict)  # адрес и время старта процесса (без токена); заполняет CoreService
    page_url_hook: Any = None  # адрес страницы с ключом доступа — только для открытия окна приложения; наружу не возвращается
    _gateway_task: Any = field(default=None, repr=False)  # фоновый автозапуск LiteLLM Proxy
    closing: Any = field(default_factory=asyncio.Event)  # ядро останавливается: потоки событий (SSE) заканчивают работу сразу

    # --- сборка -------------------------------------------------------------------------------------------------
    @classmethod
    def create(cls, config: CoreConfig | None = None, *, runtime: Runtime | None = None, tracer: Tracer | None = None, catalog: ModelCatalog | None = None) -> CoreServices:
        """Собрать ядро. ``runtime`` — явный рантайм песочницы (иначе определяется автоматически; для тестов — локальный)."""
        config = config or CoreConfig.load()
        home = config.home.ensure()
        from chebubryator3000.core.storage import open_database

        db = open_database(home.db_file)
        bus = EventBus()
        events = EventLog(db, bus)
        audit = AuditLog(db)
        identity = IdentityService(db)
        identity.ensure_defaults()
        usage = UsageService(db, timezone=config.timezone)
        budgets = BudgetManager(db, defaults=config.budgets, timezone=config.timezone)
        ledger = DecisionLedger(db)
        tracer = tracer or Tracer(cls._exporters(config))
        events.observe(tracer.journal_marker)  # решения и гейты журнала — метками в трассе (FR-OBS-002)
        catalog = catalog or ModelCatalog.load(home.catalog_file)
        gateway_keys = ProviderKeys(home.gateway_env_file)  # ключи остаются в .env шлюза и в памяти — не в окружении процесса
        gateway = GatewayClient(config.gateway, catalog, usage=usage, budgets=budgets, tracer=tracer, call_log=home.logs_dir / "gateway.jsonl", keys=gateway_keys, proxy=config.proxy)
        interactions = InteractionService(db, events, audit)
        notifications = NotificationService(db, events)
        sessions = SessionService(db, events)
        rule_store = RuleStore(db, audit)
        judge = ModelJudge(gateway) if config.permissions.judge != "off" else None
        policy = PolicyEngine(config.permissions, grants=interactions.grants, judge=judge, ledger=ledger, host_tools=config.sandbox.host_tools, audit=audit)
        memory = MemoryService(db, gateway=gateway, events=events, audit=audit, config=config.memory) if config.memory.get("write_policy", "explicit") != OFF else None
        frameworks = FrameworkRegistry(db, home=home, events=events, audit=audit, sessions=sessions)
        sandbox = SandboxService(config.sandbox, db=db, home=home, audit=audit, runtime=runtime)
        services = cls(
            config=config,
            home=home,
            catalog=catalog,
            tracer=tracer,
            db=db,
            bus=bus,
            events=events,
            audit=audit,
            identity=identity,
            projects=ProjectService(db),
            roles=RoleService(db),
            runs=RunService(db),
            tasks=TaskService(db, events, home=home, budgets=budgets, notifications=notifications),
            sessions=sessions,
            interactions=interactions,
            notifications=notifications,
            ledger=ledger,
            decisions=DecisionRegistry(),
            usage=usage,
            budgets=budgets,
            gateway=gateway,
            policy=policy,
            rule_store=rule_store,
            registry=ToolRegistry(max_output_chars=config.context.tool_output_max_chars, artifacts_dir=home.artifacts_dir),
            sandbox=sandbox,
            gates=GateRunner(sandbox),
            compiler=SystemPromptCompiler(config.context, home),
            context=ContextManager(config.context),
            skills=SkillIndex(),
            memory=memory,
            frameworks=frameworks,
            profiles=ProfileService(db, home=home),
            workspace=WorkspaceService(db, home=home),
            gateway_keys=gateway_keys,
        )
        services.policy.rules_provider = services.session_rules
        services.decisions.on_change = services._boundary_changed
        services.loop = AgentLoop(services)
        services.orchestration = Orchestrator(services)
        services.conversation = ConversationService(services)
        services.explain = ExplanationService(services)
        services.readiness = ReadinessService(services)
        services.evals = EvalService(services)
        services.learning = LearningService(services)
        services.decisions.gate = services.evals.require_basis
        services.procedures = ProcedureEngine(services)
        services.openspec = OpenSpecService(db, events, workspace=services.workspace, tasks=services.tasks, notifications=services.notifications)
        register_openspec_actions(services.procedures.actions, services)
        outbox = config.outbox
        services.secrets = SecretStore(home.secrets_file, home.secrets_key_file)
        services.connectors = ConnectorRegistry(http=Http(timeout_s=30.0, proxy=config.proxy), secrets=services.secrets, services=services)
        services.outbox = OutboxService(db, events, services.connectors, services, max_attempts=int(outbox.get("max_attempts", 5)), backoff_s=float(outbox.get("backoff_s", 2.0)), poll_s=float(outbox.get("poll_s", 5.0)))
        services.connectors.register(NotifyConnector(services.connectors.context()))  # уведомления — всегда; наружу тоже только через аутбокс
        services.connectors.load(config.connectors)
        services.connectors.declare(services.procedures.actions)
        register_outbox_actions(services.procedures.actions, services)
        services.mcp = McpService(services)
        services.hooks = HookService(services)
        services.channels = ChannelDelivery(services)
        services.notifications.mirror = [name for name in (config.notifications or {}).get("channels") or [] if name in ChannelDelivery.CHANNELS]
        services.plugins = PluginService(services)
        services.scheduler = SchedulerService(services)
        services.calendar = CalendarService(services)
        services.calendar.register_connectors()
        services.triggers = TriggerService(services)  # входящие события коннекторов: вебхуки и опрос → задачи  # внешние календари с записью — коннекторы аутбокса (до сбора их инструментов)
        services.register_core_tools()
        for tool in services.connectors.tools():
            services.registry.register(tool)
        services.discover_skills()
        frameworks.skills_provider = services.installed_skill_names
        frameworks.roles = services.roles  # роли фреймворка — в проектное хранилище (FR-ROLE-003)
        frameworks.agent_principal = services.agent_principal  # роли агентов — субъекту ядра
        frameworks.install_builtins()
        return services

    @staticmethod
    def _exporters(config: CoreConfig) -> list[Any]:
        exporters: list[Any] = [InMemoryExporter()]
        if config.telemetry.otlp_endpoint:
            exporters.append(OtlpHttpExporter(config.telemetry.otlp_endpoint, config.telemetry.otlp_headers))
        return exporters

    def _boundary_changed(self, point: Any, decider: str | None, scope: str, by: Actor) -> None:
        """D10: границу «код — модель» двигает только человек — запись в аудит и событие решений (FR-OBS-008)."""
        self.audit.record("decision.boundary_changed", actor=by, object=point.id, detail={"decider": decider, "scope": scope})
        session = self.sessions.get(scope) if scope else None
        self.events.append(
            "decision",
            session.id if session else "",
            by,
            {"kind": "boundary", "point": "D10", "decider": HUMAN, "action": "bind" if decider else "unbind", "target": point.id, "assigned": decider, "scope": scope, "declared_level": self.decisions.declared_level()},
        )

    def register_core_tools(self) -> None:
        """Базовые инструменты (FR-CORE-006, FR-MEM-004); расширения (MCP, коннекторы) регистрируются отдельно."""
        context = self.config.context
        for tool in (FsRead(), FsWrite(), FsEdit(), FsPatch(), FsTree(), Glob(), Grep(), Shell(), ShellOutput(), Code(), AskUser(), Plan(), SkillTool(self.skills, section_chars=context.skill_section_chars, picker=SectionPicker(self.gateway) if context.skill_picker == "model" else None), ToolSearchTool(self.registry), ProgressTool(), *MEMORY_TOOLS, *SCHEDULER_TOOLS, *repo_tools()):
            self.registry.register(tool)
        if self.connectors is not None:  # веб-инструменты ассистента — сеть на хосте, тем же клиентом, что у коннекторов
            self.registry.register(WebSearch(self.connectors.http, self))
            self.registry.register(WebFetch(self.connectors.http, self))
        if self.calendar is not None:  # календари ассистента
            for tool in calendar_tools(self.calendar):
                self.registry.register(tool)
        if self.loop is not None:
            self.registry.register(SubagentTool(self.loop))
        if self.loop is not None and self.orchestration is not None:  # инструменты оркестрации: подзадачи, назначение, ожидание, сообщения (FR-FLOW-010)
            for tool in orchestration_tools(self.orchestration):
                self.registry.register(tool)
        if self.config.sandbox.host_tools:
            self.registry.register(HostShell())

    def discover_skills(self) -> None:
        self.skills.discover([("owner", self.home.skills_dir, True), *self.plugin_skill_roots()])

    def plugin_skill_roots(self) -> list[tuple[str, Path, bool]]:
        """Навыки установленных расширений — область «плагин»: сразу после владельца, из доверенного хранилища."""
        return self.plugins.skill_roots() if self.plugins is not None else []

    def installed_skill_names(self) -> set[str]:
        """Навыки, на которые манифесту разрешено ссылаться: уже установленные или лежащие в бандле."""
        return set(self.skills.names())

    # --- то, что цикл берёт у ядра ----------------------------------------------------------------------------
    @property
    def read_max_tokens(self) -> int:
        return self.config.context.read_max_tokens

    def project_id_of(self, session_id: str) -> str | None:
        session = self.sessions.get(session_id)
        return session.project_id if session else None

    def task_kind_of(self, session_id: str) -> str | None:
        session = self.sessions.get(session_id)
        task = self.tasks.get(session.task_id) if session and session.task_id else None
        return task.kind if task else None

    def agent_principal(self) -> Any:
        """Субъект-агент ядра: от его имени идут ходы и ему достаются роли агентов установленных фреймворков."""
        return self.identity.create_agent(AGENT_NAME, key=AGENT_KEY)

    @property
    def actions(self) -> Any:
        return self.procedures.actions if self.procedures is not None else None

    def config_rules(self) -> list[PermissionRule]:
        return config_rules(self.config.permissions.rules)

    def session_rules(self, session_id: str) -> list[PermissionRule]:
        """Эффективные правила сессии: конфиг владельца → система (хранилище) → фреймворки системы → проект → сессия → разовые (FR-FW-005)."""
        project_id = self.project_id_of(session_id)
        rules = [*self.config_rules(), *self.rule_store.for_system()]
        if self.frameworks is not None:
            rules.extend(self.frameworks.rules_for(session_id, project_id))
        if project_id:
            rules.extend(self.rule_store.for_project(project_id))
        rules.extend(self.rule_store.for_session(session_id))
        return rules

    def rules_for(self, session: Any) -> list[PermissionRule]:
        return self.session_rules(session.id if hasattr(session, "id") else str(session))

    def window_for(self, alias: str) -> int:
        profile = self.catalog.profile(self.gateway.resolve_alias(alias))
        return int(profile.context_window or self.config.context.window_default)

    def tool_specs(self, allowed: list[str] | None, active: set[str], session_id: str | None = None) -> list[ToolSpec]:
        """Схемы инструментов запроса: детерминированный порядок; профиль и ресурсы фреймворков могут сузить набор.

        Создание и назначение подзадач уходят из набора и из поиска инструментов, если разбор задач этого типа не отдан
        модели (режим декомпозиции, FR-FLOW-006); сам инструмент при прямом вызове отказывает по той же проверке.
        """
        allow, deny = self.frameworks.tools_for(session_id, project_id=self.project_id_of(session_id)) if self.frameworks is not None and session_id else (None, [])
        withheld = set() if not session_id or self.orchestration is None or self.orchestration.model_tools_allowed(session_id) else set(GATED_TOOLS)
        if allow is not None:
            allowed = sorted(set(allow)) if allowed is None else sorted(set(allowed) & set(allow))
        servers = self.mcp.session_servers(session_id) if self.mcp is not None and session_id else None
        specs: list[ToolSpec] = []
        self.registry.withheld = withheld
        for name in self.registry.names():
            if name in withheld or not name_matches(name, allowed) or name_matches(name, deny):
                continue
            tool = self.registry.get(name)
            if servers is not None and tool is not None and tool.namespace.startswith("mcp:") and tool.namespace[4:] not in servers:
                continue  # MCP-сервер подключён для другой сессии: его инструменты здесь не предлагаются
            if self.registry.is_deferred(name, active):
                continue
            if tool is not None:
                specs.append(tool.spec())
        return specs

    def automaton(self) -> Automaton:
        """Эталонный диалоговый автомат: встроенная таблица реплик + таблица владельца ``automaton.yaml`` (FR-UI-011)."""
        return load_automaton(self.home.automaton_file)

    def environment(self, session: Any, root: Path, cwd: Path, project: Any, alias: str, sandbox_state: dict[str, Any]) -> Any:
        status = sandbox_state
        return describe_environment(
            cwd,
            mode=self.effective_mode(session),
            interface=session.interface,
            model_alias=alias,
            sandbox=f"{status.get('sandbox_level')}, изоляция {status.get('isolation')}" + ("" if status.get("sandbox_available") else " — недоступна"),
            shell=status.get("shell") or "авто",  # какой shell достанется командам в этом рантайме
            timezone=self.config.timezone,
            owner=self.identity.owner().display_name,
            project=project.name if project else "",
        )

    def instructions_chain(self, session: Any, root: Path, cwd: Path, trusted: bool) -> AgentsChain:
        """AGENTS.md: глобальный файл владельца — всегда; проектные — только в доверенной папке (FR-ROLE-009)."""
        if not trusted:
            return load_chain(self.home, root / ".chebubryator3000-untrusted", None)  # каталог без файлов: останется только глобальный
        return load_chain(self.home, root, cwd, per_file=self.config.context.agents_md_max_bytes, total=self.config.context.agents_md_total_max_bytes)

    def framework_instructions(self, session: Any, task: Any = None) -> tuple[str, str]:
        """Инструкции действующих фреймворков; инструкции типа задачи берутся по задаче хода или задачи сессии."""
        if self.frameworks is None:
            return ("", "")
        kind = task.kind if task is not None else self.task_kind_of(session.id)
        if kind in (FREE_REQUEST, "step") and isinstance(getattr(session, "meta", None), dict) and session.meta.get("task_kind"):
            kind = str(session.meta["task_kind"])  # скрытая подзадача шага процедуры наследует инструкции типа задачи
        return self.frameworks.instructions_for(session.id, project_id=self.project_id_of(session.id), task_kind=kind)

    def skills_index(self, session: Any, root: Path, trusted: bool, only: list[str] | None = None) -> str:
        """Индекс навыков в системный промпт; ``only`` — навыки профиля агента (остальные скрыты)."""
        roots: list[tuple[str, Path, bool]] = [("owner", self.home.skills_dir, True), *self.plugin_skill_roots()]
        if self.frameworks is not None:
            roots.extend(self.frameworks.skill_roots(session.id, project_id=self.project_id_of(session.id)))
        if trusted:
            roots.extend(project_skill_roots(root, True))
        self.skills.discover(roots)
        self.skills.restrict(only)
        return self.skills.index_text()

    # --- профили агентов (FR-ROLE-011, FR-EXT-009) --------------------------------------------------------------
    def profile_for(self, name: str | None, session: Any, project: Any = None) -> Any:
        """Эффективный профиль агента: бандлы действующих фреймворков → доверенный проект → владелец → реестр."""
        if not name or self.profiles is None:
            return None
        if self.frameworks is not None:
            for item in self.frameworks.effective(session.id, project_id=self.project_id_of(session.id)):
                folder = item.profile_dir(name)
                if folder is not None:
                    return parse_profile(folder, source=item.source)
        found = self.profiles.discover(Path(project.root) if project else None, trusted=bool(project and project.trusted), extra=self.plugins.profile_roots() if self.plugins is not None else None).get(name)
        return found or self.profiles.get(name)

    def apply_profile_limits(self, profile: Any, *, run_id: str) -> None:
        """Лимиты профиля — потолки конкретного хода (только ужесточение)."""
        limits = BudgetLimits(tokens=int(profile.limits["max_tokens"]) if profile.limits.get("max_tokens") else None, money=profile.limits.get("max_money"))
        self.budgets.tighten("run", run_id, limits)

    async def memory_index(self, ctx: Any, task: Any) -> str:
        """Индекс памяти в системный промпт: личные записи, записи проекта и задачи (FR-MEM-005)."""
        if self.memory is None:
            return ""
        return self.memory.index_text(scope=self.memory_scope(ctx, task))

    def memory_scope(self, ctx: Any, task: Any = None) -> MemoryScope:
        return MemoryScope(personal=getattr(ctx, "memory_personal", True), project_id=ctx.project_id, task_id=task.id if task else ctx.task_id)

    def effective_rules_text(self, session_id: str) -> str:
        return rules_text(self.session_rules(session_id))

    # --- производные наборы фреймворков -------------------------------------------------------------------------
    def effective_mode(self, session: Any) -> str:
        """Режим сессии с потолком фреймворков: план и автомат — без правок; режим повышает только человек."""
        if self.frameworks is None:
            return session.mode
        ceiling = self.frameworks.permissions_profile(session.id, project_id=self.project_id_of(session.id)).get("mode")
        if ceiling and MODE_LEVEL.get(str(ceiling), 99) < MODE_LEVEL.get(session.mode, 0):
            return str(ceiling)
        return session.mode

    def policy_ceilings(self, session_id: str) -> dict[str, Any]:
        """Потолки прав от фреймворков: изоляция, сеть, порог подтверждений, набор инструментов — движение только
        в сторону строгости (I-09)."""
        if self.frameworks is None:
            return {}
        project_id = self.project_id_of(session_id)
        profile = self.frameworks.permissions_profile(session_id, project_id=project_id)
        ceilings: dict[str, Any] = {key: value for key, value in profile.items() if key in ("isolation", "sandbox", "network", "confirm_above", "approval", "mode")}
        allow, deny = self.frameworks.tools_for(session_id, project_id=project_id)
        if allow is not None or deny:
            ceilings["tools"] = {"allow": allow, "deny": deny}
        return ceilings

    def merge_ceilings(self, session_id: str, extra: dict[str, Any] | None = None, allowed_tools: list[str] | None = None) -> dict[str, Any]:
        """Потолки конкретного хода: фреймворки сессии + профиль агента + ограничение инструментов запроса.
        Разрешённые инструменты пересекаются, запреты объединяются, прочие ключи профиля дополняют."""
        ceilings = self.policy_ceilings(session_id)
        tools = dict(ceilings.get("tools") or {})
        for key, value in (extra or {}).items():
            if key == "tools":
                current = tools.get("allow")
                tools["allow"] = value["allow"] if current is None else sorted(set(current) & set(value["allow"]))
                tools["deny"] = sorted({*(tools.get("deny") or []), *(value.get("deny") or [])})
            else:
                ceilings[key] = value
        if allowed_tools is not None:
            current = tools.get("allow")
            tools["allow"] = sorted(set(allowed_tools)) if current is None else sorted(set(current) & set(allowed_tools))
        if tools:
            ceilings["tools"] = tools
        return ceilings

    def stop_rules(self, session_id: str | None = None) -> dict[str, Any]:
        """Стоп-правила хода: конфиг владельца, ужесточённый правилами фреймворков (меньше — раньше остановка)."""
        merged: dict[str, Any] = {**self.config.stop_rules}
        extra = self.frameworks.stop_rules_for(session_id, project_id=self.project_id_of(session_id)) if self.frameworks is not None and session_id else {}
        for key, value in extra.items():
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                continue
            merged[key] = min(int(merged[key]), int(value)) if isinstance(merged.get(key), (int, float)) else value
        nested = extra.get("identical_calls")
        if isinstance(nested, dict):
            current = merged["identical_calls"] if isinstance(merged.get("identical_calls"), dict) else {}
            merged["identical_calls"] = {**current, **{name: min(int(current.get(name, number)), int(number)) for name, number in nested.items()}}
        return merged

    def apply_framework_limits(self, session_id: str, *, run_id: str, task_id: str | None) -> dict[str, float]:
        """Бюджеты фреймворков — потолки конкретного хода (и задачи): ниже только ужесточение (FR-LLM-005, I-09)."""
        if self.frameworks is None:
            return {}
        limits = self.frameworks.limits_for(session_id, project_id=self.project_id_of(session_id))
        per_work: dict[str, float] = {}
        daily: dict[str, float] = {}
        for key, value in limits.items():
            target = LIMIT_FIELDS.get(key)
            if target is None:
                continue
            bucket = daily if target[1] else per_work
            bucket[target[0]] = min(bucket.get(target[0], float("inf")), float(value))
        if per_work:
            whole = BudgetLimits(tokens=int(per_work["tokens"]) if "tokens" in per_work else None, money=per_work.get("money"), steps=int(per_work["steps"]) if "steps" in per_work else None)
            self.budgets.tighten("run", run_id, whole)
            if task_id:
                self.budgets.tighten("task", task_id, BudgetLimits(tokens=int(per_work["tokens"]) if "tokens" in per_work else None, money=per_work.get("money")))
        for kind, value in daily.items():
            self.budgets.tighten("run", run_id, BudgetLimits(**{kind: value, "period": "day"}))
        return {key: value for key, value in limits.items() if key in LIMIT_FIELDS}

    def apply_decisions(self, session_id: str) -> dict[str, str]:
        """Точечные решения D1–D6 из фреймворков сессии — в привязки реестра (фреймворк активирован человеком)."""
        if self.frameworks is None:
            return {}
        overrides = self.frameworks.decision_overrides(session_id, project_id=self.project_id_of(session_id))
        if not overrides:
            return {}
        effective = self.frameworks.effective(session_id, project_id=self.project_id_of(session_id))
        source = "frameworks:" + ",".join(item.ref for item in effective)
        builtin_ids = set(builtin_manifests())
        applied: dict[str, str] = {}
        for point, decider in overrides.items():
            holder = next((item for item in reversed(effective) if point in self.frameworks.decision_overrides_for(item)), None)
            report = str(((holder.manifest.get("agency") or {}).get("eval")) or "") if holder is not None and str(holder.manifest.get("id")) not in builtin_ids else ""
            try:
                self.decisions.override(point, decider, scope=session_id, source=source, eval_report=report or None)
            except Chebubryator3000Error as exc:  # без отчёта eval точка остаётся за кодом (FR-FW-013): отказ — в журнал сессии
                log.warning("Точка не отдана модели: нет основания", point=point, framework=holder.ref if holder else "", error=str(exc))
                self.events.append("decision", session_id, SYSTEM_ACTOR, {"kind": "boundary_denied", "point": point, "decider": decider, "source": holder.ref if holder else source, "code": exc.code, "message": str(exc)})
                continue
            applied[point] = decider
        return applied

    # --- жизненный цикл -----------------------------------------------------------------------------------------
    async def start(self) -> list[Any]:
        """Старт процесса: восстановление после сбоя — прерванные ходы, ожидающие запросы, задания планировщика (NFR-004)."""
        interrupted = await self.loop.recover() if self.loop is not None else []
        self.interactions.rehydrate()
        if self.procedures is not None:
            resumed = await self.procedures.recover()  # ожидающие человека процедуры продолжаются, оборванные — ждут решения
        else:
            resumed = []
        if self.outbox is not None:
            self.outbox.start()  # одобренные предложения и повторы после 429 уходят в фоне
            await self.outbox.flush()
        if self.hooks is not None:
            self.hooks.start()  # события журнала — декларативным хукам фреймворков
        if self.channels is not None:
            self.channels.start()  # уведомления — во внешние каналы владельца
        if self.scheduler is not None:
            recovered = await self.scheduler.tick()  # пропущенные за время простоя: догнать или пропустить — по заданию
            self.scheduler.start()
        else:
            recovered = {}
        self._gateway_task = asyncio.create_task(self.ensure_gateway(), name="gateway-autostart") if self.config.gateway.mode == "litellm" and self.config.gateway.autostart else None  # режим litellm: прокси поднимается ядром (FR-LLM-001); прямой режим ничего не запускает
        return {"interrupted_runs": interrupted, "resumed_procedures": resumed, "scheduler": recovered}

    async def ensure_gateway(self) -> tuple[bool, str]:
        """Поднять LiteLLM Proxy, если он не отвечает (``gateway.autostart``, FR-LLM-001). Работает в фоне: ядро не ждёт
        шлюза, а пояснение о результате лежит в ``gateway_note`` — его показывает интерфейс (FR-UI-017)."""
        from chebubryator3000.core.gateway.litellm import GatewayProcess

        if self.config.gateway.mode != "litellm":
            self.gateway_note = "Прямой режим: LiteLLM не нужен"
            return False, self.gateway_note
        process = GatewayProcess(self.config, self.catalog)
        self.gateway_process = process
        try:
            _started, self.gateway_note = await process.ensure()
        except Exception as exc:  # noqa: BLE001 - шлюз не обязателен для старта ядра: отказ объясняется, а не роняет ядро
            self.gateway_note = f"Шлюз не запущен: {type(exc).__name__}: {exc}"
            log.warning("Автозапуск шлюза не удался", error=self.gateway_note)
        return await self.gateway.health(force=True), self.gateway_note

    def request_restart(self) -> bool:
        """Перезапуск ядра по команде из интерфейса (FR-UI-020): служба процесса останавливает это ядро и поднимает новое.
        ``False`` — ядро собрано без службы процесса (тест, headless): перезапустить может только владелец процесса."""
        if self.restart_hook is None:
            return False
        self.restart_hook()
        return True

    async def close(self) -> None:
        self.closing.set()  # долгие ответы (поток событий) заканчиваются сами — остановка не ждёт их таймаутов
        if self._gateway_task is not None:
            self._gateway_task.cancel()
            self._gateway_task = None
        if self.gateway_process is not None:
            self.gateway_process.stop()  # прокси поднятый ядром останавливается вместе с ним
            self.gateway_process = None
        if self.scheduler is not None:
            await self.scheduler.stop()
        if self.triggers is not None:
            await self.triggers.wait()  # фоновые запуски по событиям
        if self.procedures is not None:
            await self.procedures.shutdown()  # фоновые продолжения процедур; ожидающие человека поднимет recover
        if self.orchestration is not None:
            await self.orchestration.shutdown()  # фоновые исполнения подзадач
        if self.loop is not None:
            await self.sandbox.shutdown()
        if self.outbox is not None:
            await self.outbox.stop()
        if self.channels is not None:
            await self.channels.stop()
        if self.connectors is not None:
            await self.connectors.close()
        if self.mcp is not None:
            await self.mcp.close()
        if self.hooks is not None:
            await self.hooks.stop()
        await self.gateway.close()
        self.tracer.close()
        try:
            self.db.close()
        except Exception:  # noqa: BLE001 - закрытие не должно мешать завершению
            pass

    def bind_decision(self, point: str, decider: str, *, scope: str = "system", by: Actor, eval_report: str | None = None) -> Any:
        """Сдвинуть границу «код — модель» (D10): только человек и, при передаче модели, только с отчётом eval,
        где падение качества не подтвердилось (FR-FW-013)."""
        return self.decisions.bind(point, decider, scope=scope, by=by, eval_report=eval_report)

    def to_dict(self) -> dict[str, Any]:
        return {
            "home": str(self.home.root),
            "gateway": self.config.gateway.url,
            "gateway_mode": self.config.gateway.mode,
            "tools": self.registry.names(),
            "skills": self.skills.names(),
            "decisions": self.decisions.to_dict(),
            "connectors": self.connectors.names() if self.connectors is not None else [],
            "frameworks": [{"id": framework.id, "version": framework.current_version, "status": framework.status} for framework in self.frameworks.list()] if self.frameworks is not None else [],
            "profiles": [profile.to_dict() for profile in self.profiles.list()] if self.profiles is not None else [],
        }


def dump_state(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str), encoding="utf-8")


__all__ = ["CoreServices", "dump_state"]
