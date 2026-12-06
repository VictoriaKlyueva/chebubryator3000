"""Схема SQLite (WAL). Каждая миграция — список SQL-операторов; применяется один раз по ``user_version``.

Append-only таблицы (журнал, аудит, журнал исполнения, учёт расхода, ledger решений) защищены триггерами:
UPDATE и DELETE прерывают транзакцию (I-06, FR-OBS-006). Удаление аудита — только владельцем и с записью
(``AuditService.purge``), вне триггеров.
"""

from __future__ import annotations

MIGRATIONS: list[list[str]] = [
    # --- миграция 1: фундамент ----------------------------------------------------------------------------
    [
        # Журнал событий (ADR-0003)
        """CREATE TABLE IF NOT EXISTS events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            task_id TEXT,
            run_id TEXT,
            type TEXT NOT NULL,
            actor_kind TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            actor_name TEXT NOT NULL DEFAULT '',
            ts REAL NOT NULL,
            trace_id TEXT,
            payload TEXT NOT NULL DEFAULT '{}'
        )""",
        "CREATE INDEX IF NOT EXISTS events_session ON events (session_id, seq)",
        "CREATE INDEX IF NOT EXISTS events_task ON events (task_id, seq)",
        "CREATE INDEX IF NOT EXISTS events_trace ON events (trace_id)",
        "CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events"
        " BEGIN SELECT RAISE(ABORT, 'events: append-only (I-06)'); END",
        "CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events"
        " BEGIN SELECT RAISE(ABORT, 'events: append-only (I-06)'); END",
        # Идентичность и организация
        """CREATE TABLE IF NOT EXISTS principals (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            display_name TEXT NOT NULL,
            is_owner INTEGER NOT NULL DEFAULT 0,
            contacts TEXT NOT NULL DEFAULT '{}',
            meta TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS projects (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            root TEXT NOT NULL UNIQUE,
            description TEXT NOT NULL DEFAULT '',
            settings TEXT NOT NULL DEFAULT '{}',
            trusted INTEGER NOT NULL DEFAULT 0,
            trusted_by TEXT,
            trusted_at REAL,
            created_at REAL NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS roles (
            id TEXT PRIMARY KEY,
            project_id TEXT,
            name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            principal_kind TEXT NOT NULL DEFAULT 'any',
            rights TEXT NOT NULL DEFAULT '[]',
            task_rights TEXT NOT NULL DEFAULT '[]',
            step_rights TEXT NOT NULL DEFAULT '[]',
            cardinality INTEGER,
            isolation TEXT,
            profile TEXT,
            separation_from TEXT NOT NULL DEFAULT '[]',
            source TEXT NOT NULL DEFAULT 'project',
            UNIQUE (project_id, name, source)
        )""",
        """CREATE TABLE IF NOT EXISTS role_bindings (
            id TEXT PRIMARY KEY,
            project_id TEXT,
            principal_id TEXT NOT NULL,
            role_id TEXT NOT NULL,
            role_name TEXT NOT NULL,
            created_at REAL NOT NULL,
            UNIQUE (project_id, principal_id, role_name)
        )""",
        """CREATE TABLE IF NOT EXISTS agent_profiles (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            description TEXT NOT NULL DEFAULT '',
            instructions TEXT NOT NULL DEFAULT '',
            model_alias TEXT,
            tools TEXT NOT NULL DEFAULT '[]',
            skills TEXT NOT NULL DEFAULT '[]',
            permission_mode TEXT NOT NULL DEFAULT 'default',
            limits TEXT NOT NULL DEFAULT '{}',
            source TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )""",
        # Сессии и ходы
        """CREATE TABLE IF NOT EXISTS sessions (
            id TEXT PRIMARY KEY,
            project_id TEXT,
            task_id TEXT,
            title TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            interface TEXT,
            cwd TEXT,
            mode TEXT NOT NULL DEFAULT 'default',
            frameworks TEXT NOT NULL DEFAULT '[]',
            meta TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS sessions_task ON sessions (task_id)",
        "CREATE INDEX IF NOT EXISTS sessions_updated ON sessions (updated_at)",
        """CREATE TABLE IF NOT EXISTS runs (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            task_id TEXT,
            parent_run_id TEXT,
            trace_id TEXT,
            status TEXT NOT NULL,
            stop_reason TEXT,
            started_at REAL NOT NULL,
            ended_at REAL,
            usage TEXT NOT NULL DEFAULT '{}',
            model_alias TEXT,
            profile TEXT,
            principal_kind TEXT NOT NULL DEFAULT 'agent',
            principal_id TEXT NOT NULL,
            meta TEXT NOT NULL DEFAULT '{}'
        )""",
        "CREATE INDEX IF NOT EXISTS runs_session ON runs (session_id)",
        "CREATE INDEX IF NOT EXISTS runs_task ON runs (task_id)",
        "CREATE INDEX IF NOT EXISTS runs_trace ON runs (trace_id)",
        """CREATE TABLE IF NOT EXISTS run_state (
            run_id TEXT PRIMARY KEY,
            read_paths TEXT NOT NULL DEFAULT '[]',
            state TEXT NOT NULL DEFAULT '{}'
        )""",
        """CREATE TABLE IF NOT EXISTS session_grants (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            tool TEXT NOT NULL,
            matcher TEXT NOT NULL DEFAULT '*',
            action_hash TEXT,
            granted_by_kind TEXT NOT NULL,
            granted_by_id TEXT NOT NULL,
            created_at REAL NOT NULL,
            expires_at REAL
        )""",
        "CREATE INDEX IF NOT EXISTS grants_session ON session_grants (session_id, tool)",
        # Задачи
        """CREATE TABLE IF NOT EXISTS tasks (
            id TEXT PRIMARY KEY,
            project_id TEXT,
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            goal TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL,
            priority TEXT NOT NULL DEFAULT 'normal',
            deadline REAL,
            parent_id TEXT,
            assignee_role TEXT,
            assignee_kind TEXT,
            assignee_id TEXT,
            hidden INTEGER NOT NULL DEFAULT 0,
            trigger TEXT NOT NULL DEFAULT '{}',
            created_by_kind TEXT NOT NULL,
            created_by_id TEXT NOT NULL,
            budget TEXT NOT NULL DEFAULT '{}',
            usage TEXT NOT NULL DEFAULT '{}',
            procedure_run_id TEXT,
            agency_declared TEXT,
            meta TEXT NOT NULL DEFAULT '{}',
            rework_count INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS tasks_status ON tasks (status)",
        "CREATE INDEX IF NOT EXISTS tasks_project ON tasks (project_id, status)",
        "CREATE INDEX IF NOT EXISTS tasks_parent ON tasks (parent_id)",
        """CREATE TABLE IF NOT EXISTS acceptance_criteria (
            id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            position INTEGER NOT NULL,
            description TEXT NOT NULL,
            verifier TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'pending',
            held_out_ref TEXT,
            witness TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS criteria_task ON acceptance_criteria (task_id, position)",
        """CREATE TABLE IF NOT EXISTS task_dependencies (
            task_id TEXT NOT NULL,
            blocked_by TEXT NOT NULL,
            PRIMARY KEY (task_id, blocked_by)
        )""",
        """CREATE TABLE IF NOT EXISTS comments (
            id TEXT PRIMARY KEY,
            task_id TEXT,
            changeset_id TEXT,
            author_kind TEXT NOT NULL,
            author_id TEXT NOT NULL,
            author_name TEXT NOT NULL DEFAULT '',
            body TEXT NOT NULL,
            created_at REAL NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS comments_task ON comments (task_id)",
        """CREATE TABLE IF NOT EXISTS changesets (
            id TEXT PRIMARY KEY,
            task_id TEXT,
            author_kind TEXT NOT NULL,
            author_id TEXT NOT NULL,
            adapter TEXT NOT NULL,
            ref TEXT NOT NULL DEFAULT '',
            base_ref TEXT NOT NULL DEFAULT '',
            diff_ref TEXT NOT NULL DEFAULT '',
            report TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'proposed',
            review TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS gate_results (
            id TEXT PRIMARY KEY,
            task_id TEXT,
            changeset_id TEXT,
            run_id TEXT,
            node_id TEXT,
            verifier TEXT NOT NULL DEFAULT '{}',
            result TEXT NOT NULL,
            evidence_ref TEXT,
            detail TEXT NOT NULL DEFAULT '{}',
            actor_kind TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            trace_id TEXT,
            created_at REAL NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS gate_results_task ON gate_results (task_id, created_at)",
        """CREATE TABLE IF NOT EXISTS task_files (
            path TEXT NOT NULL,
            format TEXT NOT NULL,
            task_id TEXT,
            content_hash TEXT NOT NULL,
            last_synced REAL NOT NULL,
            PRIMARY KEY (path, format)
        )""",
        """CREATE TABLE IF NOT EXISTS spec_artifacts (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            version INTEGER NOT NULL DEFAULT 1,
            parent_id TEXT,
            path TEXT NOT NULL DEFAULT '',
            name TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL DEFAULT '{}',
            content_hash TEXT NOT NULL DEFAULT '',
            change_id TEXT,
            meta TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS spec_artifacts_change ON spec_artifacts (change_id, kind)",
        """CREATE TABLE IF NOT EXISTS spec_links (
            requirement_id TEXT NOT NULL,
            link_kind TEXT NOT NULL,
            target_id TEXT NOT NULL,
            PRIMARY KEY (requirement_id, link_kind, target_id)
        )""",
        # Взаимодействия с человеком
        """CREATE TABLE IF NOT EXISTS interactions (
            id TEXT PRIMARY KEY,
            session_id TEXT,
            task_id TEXT,
            run_id TEXT,
            type TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            payload TEXT NOT NULL DEFAULT '{}',
            action_hash TEXT,
            state TEXT NOT NULL DEFAULT 'pending',
            created_at REAL NOT NULL,
            timeout_at REAL,
            answered_at REAL,
            answered_by_kind TEXT,
            answered_by_id TEXT,
            answer TEXT NOT NULL DEFAULT '{}',
            interface TEXT
        )""",
        "CREATE INDEX IF NOT EXISTS interactions_pending ON interactions (state, created_at)",
        """CREATE TABLE IF NOT EXISTS notifications (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            text TEXT NOT NULL,
            session_id TEXT,
            task_id TEXT,
            data TEXT NOT NULL DEFAULT '{}',
            delivered_to TEXT NOT NULL DEFAULT '[]',
            ack TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL,
            read_at REAL
        )""",
        # Фреймворки
        """CREATE TABLE IF NOT EXISTS frameworks (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            current_version TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'draft',
            trust TEXT NOT NULL DEFAULT 'untrusted',
            trusted_by TEXT,
            trusted_at REAL,
            path TEXT NOT NULL DEFAULT '',
            allowed_scopes TEXT NOT NULL DEFAULT '[]',
            extends TEXT,
            meta TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS framework_versions (
            framework_id TEXT NOT NULL,
            version TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            manifest TEXT NOT NULL,
            path TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'saved',
            created_at REAL NOT NULL,
            PRIMARY KEY (framework_id, version)
        )""",
        """CREATE TABLE IF NOT EXISTS installations (
            id TEXT PRIMARY KEY,
            framework_id TEXT NOT NULL,
            version TEXT NOT NULL,
            scope TEXT NOT NULL,
            scope_ref TEXT NOT NULL DEFAULT '',
            priority INTEGER NOT NULL DEFAULT 0,
            enabled INTEGER NOT NULL DEFAULT 1,
            params TEXT NOT NULL DEFAULT '{}',
            installed_by TEXT NOT NULL DEFAULT '',
            installed_at REAL NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS installations_scope ON installations (scope, scope_ref, priority)",
        # Запуски процедур
        """CREATE TABLE IF NOT EXISTS procedure_runs (
            id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            procedure TEXT NOT NULL,
            framework_id TEXT,
            framework_version TEXT,
            session_id TEXT,
            status TEXT NOT NULL,
            current_node TEXT,
            context TEXT NOT NULL DEFAULT '{}',
            awaiting TEXT NOT NULL DEFAULT '{}',
            attempts TEXT NOT NULL DEFAULT '{}',
            started_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            ended_at REAL
        )""",
        """CREATE TABLE IF NOT EXISTS step_instances (
            id TEXT PRIMARY KEY,
            procedure_run_id TEXT NOT NULL,
            node_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            executor TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL,
            attempt INTEGER NOT NULL DEFAULT 1,
            inputs TEXT NOT NULL DEFAULT '{}',
            outputs TEXT NOT NULL DEFAULT '{}',
            decider TEXT,
            actor_kind TEXT,
            actor_id TEXT,
            run_id TEXT,
            detail TEXT NOT NULL DEFAULT '{}',
            started_at REAL,
            ended_at REAL
        )""",
        "CREATE INDEX IF NOT EXISTS steps_run ON step_instances (procedure_run_id, node_id, attempt)",
        """CREATE TABLE IF NOT EXISTS candidates (
            id TEXT PRIMARY KEY,
            procedure_run_id TEXT NOT NULL,
            node_id TEXT NOT NULL,
            attempt INTEGER NOT NULL,
            context_ref TEXT NOT NULL DEFAULT '',
            workspace_ref TEXT NOT NULL DEFAULT '',
            scores TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'pending',
            detail TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL
        )""",
        # Расход, бюджеты, решения
        """CREATE TABLE IF NOT EXISTS usage_records (
            id TEXT PRIMARY KEY,
            ts REAL NOT NULL,
            day TEXT NOT NULL,
            owner_id TEXT,
            project_id TEXT,
            task_id TEXT,
            run_id TEXT,
            step TEXT,
            role TEXT,
            interface TEXT,
            purpose TEXT NOT NULL,
            model TEXT NOT NULL DEFAULT '',
            alias TEXT NOT NULL DEFAULT '',
            deployment TEXT NOT NULL DEFAULT '',
            tokens_in INTEGER NOT NULL DEFAULT 0,
            tokens_out INTEGER NOT NULL DEFAULT 0,
            cache_read INTEGER NOT NULL DEFAULT 0,
            cache_write INTEGER NOT NULL DEFAULT 0,
            reasoning INTEGER NOT NULL DEFAULT 0,
            cost REAL NOT NULL DEFAULT 0,
            cost_known INTEGER NOT NULL DEFAULT 1,
            latency_ms INTEGER NOT NULL DEFAULT 0,
            success INTEGER NOT NULL DEFAULT 1,
            error TEXT,
            trace_id TEXT,
            meta TEXT NOT NULL DEFAULT '{}'
        )""",
        "CREATE INDEX IF NOT EXISTS usage_day ON usage_records (day)",
        "CREATE INDEX IF NOT EXISTS usage_task ON usage_records (task_id)",
        "CREATE INDEX IF NOT EXISTS usage_run ON usage_records (run_id)",
        "CREATE TRIGGER IF NOT EXISTS usage_no_update BEFORE UPDATE ON usage_records"
        " BEGIN SELECT RAISE(ABORT, 'usage_records: append-only'); END",
        "CREATE TRIGGER IF NOT EXISTS usage_no_delete BEFORE DELETE ON usage_records"
        " BEGIN SELECT RAISE(ABORT, 'usage_records: append-only'); END",
        """CREATE TABLE IF NOT EXISTS budgets (
            scope TEXT NOT NULL,
            scope_ref TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL,
            period TEXT NOT NULL DEFAULT '',
            soft REAL,
            hard REAL,
            source TEXT NOT NULL DEFAULT 'config',
            PRIMARY KEY (scope, scope_ref, kind, period)
        )""",
        """CREATE TABLE IF NOT EXISTS decision_ledger (
            id TEXT PRIMARY KEY,
            ts REAL NOT NULL,
            point TEXT NOT NULL,
            mode TEXT NOT NULL,
            decider TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT '{}',
            questions TEXT NOT NULL DEFAULT '{}',
            answer TEXT NOT NULL DEFAULT '{}',
            action TEXT NOT NULL DEFAULT '',
            baseline TEXT NOT NULL DEFAULT '',
            outcome TEXT,
            latency_ms INTEGER NOT NULL DEFAULT 0,
            trace_id TEXT,
            run_id TEXT,
            task_id TEXT,
            model TEXT NOT NULL DEFAULT ''
        )""",
        "CREATE INDEX IF NOT EXISTS ledger_point ON decision_ledger (point, mode)",
        "CREATE TRIGGER IF NOT EXISTS ledger_no_update BEFORE UPDATE ON decision_ledger"
        " BEGIN SELECT RAISE(ABORT, 'decision_ledger: append-only'); END",
        "CREATE TRIGGER IF NOT EXISTS ledger_no_delete BEFORE DELETE ON decision_ledger"
        " BEGIN SELECT RAISE(ABORT, 'decision_ledger: append-only'); END",
        # Исполнение в песочнице, аудит, снимки, блокировки
        """CREATE TABLE IF NOT EXISTS exec_log (
            id TEXT PRIMARY KEY,
            run_id TEXT,
            task_id TEXT,
            command TEXT NOT NULL,
            profile TEXT NOT NULL DEFAULT '',
            sandbox TEXT NOT NULL DEFAULT '{}',
            cwd TEXT NOT NULL DEFAULT '',
            exit_code INTEGER,
            changed_files TEXT NOT NULL DEFAULT '[]',
            started_at REAL NOT NULL,
            duration_ms INTEGER NOT NULL DEFAULT 0,
            output_ref TEXT
        )""",
        "CREATE INDEX IF NOT EXISTS exec_log_task ON exec_log (task_id, started_at)",
        "CREATE TRIGGER IF NOT EXISTS exec_no_update BEFORE UPDATE ON exec_log"
        " BEGIN SELECT RAISE(ABORT, 'exec_log: append-only'); END",
        "CREATE TRIGGER IF NOT EXISTS exec_no_delete BEFORE DELETE ON exec_log"
        " BEGIN SELECT RAISE(ABORT, 'exec_log: append-only'); END",
        """CREATE TABLE IF NOT EXISTS audit (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            actor_kind TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            action TEXT NOT NULL,
            object TEXT NOT NULL DEFAULT '',
            detail TEXT NOT NULL DEFAULT '{}',
            trace_id TEXT
        )""",
        "CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit"
        " BEGIN SELECT RAISE(ABORT, 'audit: append-only (FR-OBS-006)'); END",
        "CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit"
        " BEGIN SELECT RAISE(ABORT, 'audit: append-only (FR-OBS-006)'); END",
        """CREATE TABLE IF NOT EXISTS workspace_snapshots (
            id TEXT PRIMARY KEY,
            project_id TEXT,
            task_id TEXT,
            run_id TEXT,
            adapter TEXT NOT NULL,
            ref TEXT NOT NULL DEFAULT '',
            root TEXT NOT NULL DEFAULT '',
            meta TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS snapshots_project ON workspace_snapshots (project_id, created_at)",
        """CREATE TABLE IF NOT EXISTS artifact_locks (
            path TEXT PRIMARY KEY,
            task_id TEXT,
            run_id TEXT,
            created_at REAL NOT NULL
        )""",
        # Память
        """CREATE TABLE IF NOT EXISTS memory_records (
            id TEXT PRIMARY KEY,
            namespace TEXT NOT NULL,
            project_id TEXT,
            task_id TEXT,
            type TEXT NOT NULL,
            content TEXT NOT NULL,
            source_session TEXT,
            source_task TEXT,
            author_kind TEXT NOT NULL,
            author_id TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            confidence REAL NOT NULL DEFAULT 0.8,
            links TEXT NOT NULL DEFAULT '[]',
            embedding BLOB,
            embedding_model TEXT,
            active INTEGER NOT NULL DEFAULT 1,
            meta TEXT NOT NULL DEFAULT '{}'
        )""",
        "CREATE INDEX IF NOT EXISTS memory_ns ON memory_records (namespace, active, type)",
        "CREATE INDEX IF NOT EXISTS memory_project ON memory_records (project_id, active)",
        """CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
            record_id UNINDEXED,
            content,
            tokenize = 'unicode61 remove_diacritics 2'
        )""",
        # Аутбокс, планировщик, расширения
        """CREATE TABLE IF NOT EXISTS outbox (
            id TEXT PRIMARY KEY,
            connector TEXT NOT NULL,
            action TEXT NOT NULL,
            payload TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'proposed',
            idempotency_key TEXT NOT NULL,
            gate TEXT NOT NULL DEFAULT '{}',
            gate_result TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at REAL,
            created_by_kind TEXT NOT NULL,
            created_by_id TEXT NOT NULL,
            task_id TEXT,
            run_id TEXT,
            response TEXT NOT NULL DEFAULT '{}',
            error TEXT,
            created_at REAL NOT NULL,
            sent_at REAL
        )""",
        "CREATE UNIQUE INDEX IF NOT EXISTS outbox_idem ON outbox (connector, idempotency_key)",
        "CREATE INDEX IF NOT EXISTS outbox_status ON outbox (status, next_attempt_at)",
        """CREATE TABLE IF NOT EXISTS schedule_jobs (
            id TEXT PRIMARY KEY,
            cron TEXT,
            at REAL,
            tz TEXT NOT NULL DEFAULT '',
            action TEXT NOT NULL DEFAULT '{}',
            kind TEXT NOT NULL DEFAULT 'task',
            misfire TEXT NOT NULL DEFAULT 'skip',
            enabled INTEGER NOT NULL DEFAULT 1,
            next_run REAL,
            last_run REAL,
            created_by_kind TEXT NOT NULL,
            created_by_id TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            meta TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS plugins (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            version TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL,
            path TEXT NOT NULL,
            content_hash TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '{}',
            trust TEXT NOT NULL DEFAULT 'untrusted',
            enabled INTEGER NOT NULL DEFAULT 1,
            installed_at REAL NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS eval_runs (
            id TEXT PRIMARY KEY,
            suite TEXT NOT NULL,
            config TEXT NOT NULL DEFAULT '{}',
            started_at REAL NOT NULL,
            finished_at REAL,
            results TEXT NOT NULL DEFAULT '[]',
            metrics TEXT NOT NULL DEFAULT '{}'
        )""",
        """CREATE TABLE IF NOT EXISTS handoffs (
            id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            run_id TEXT,
            content TEXT NOT NULL,
            created_at REAL NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )""",
    ],
    # --- миграция 2: правила сессии и проекта, добавленные в ходе работы (FR-FW-005, FR-FW-011) ----------------
    [
        """CREATE TABLE IF NOT EXISTS policy_rules (
            id TEXT PRIMARY KEY,
            scope TEXT NOT NULL,
            source TEXT NOT NULL,
            session_id TEXT,
            project_id TEXT,
            effect TEXT NOT NULL,
            data TEXT NOT NULL,
            created_by_kind TEXT NOT NULL,
            created_by_id TEXT NOT NULL,
            approved_by_kind TEXT,
            approved_by_id TEXT,
            active INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS policy_rules_scope ON policy_rules (scope, active)",
        "CREATE INDEX IF NOT EXISTS policy_rules_session ON policy_rules (session_id, active)",
    ],
    # --- миграция 3: профили агентов — профиль разрешений, MCP-подключения и папка (FR-ROLE-011, FR-ROLE-016) ------
    [
        "ALTER TABLE agent_profiles ADD COLUMN permissions TEXT NOT NULL DEFAULT '{}'",
        "ALTER TABLE agent_profiles ADD COLUMN mcp TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE agent_profiles ADD COLUMN path TEXT NOT NULL DEFAULT ''",
    ],
    # --- миграция 4: аутбокс — сессия предложения и запрос человека на гейте (FR-TEAM-009, ADR-0023) ----------------
    [
        "ALTER TABLE outbox ADD COLUMN session_id TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE outbox ADD COLUMN interaction_id TEXT NOT NULL DEFAULT ''",
    ],
    # --- миграция 5: расширения (плагины) — манифест, подтверждённая сводка, кто установил и фреймворки расширения (FR-EXT-006)
    [
        "ALTER TABLE plugins ADD COLUMN description TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE plugins ADD COLUMN manifest TEXT NOT NULL DEFAULT '{}'",
        "ALTER TABLE plugins ADD COLUMN installed_by_kind TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE plugins ADD COLUMN installed_by_id TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE plugins ADD COLUMN frameworks TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE plugins ADD COLUMN updated_at REAL NOT NULL DEFAULT 0",
    ],
    # --- миграция 6: планировщик (счётчики, запаздывание), входящие события (дедупликация вебхуков), кэш внешних календарей
    [
        "ALTER TABLE schedule_jobs ADD COLUMN runs INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE schedule_jobs ADD COLUMN last_task_id TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE schedule_jobs ADD COLUMN last_error TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE schedule_jobs ADD COLUMN grace_s REAL NOT NULL DEFAULT 0",
        """CREATE TABLE IF NOT EXISTS inbound_events (
            id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT '',
            payload TEXT NOT NULL DEFAULT '{}',
            task_id TEXT NOT NULL DEFAULT '',
            received_at REAL NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS inbound_events_source ON inbound_events (source, received_at)",
        """CREATE TABLE IF NOT EXISTS calendar_cache (
            name TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            etag TEXT NOT NULL DEFAULT '',
            fetched_at REAL NOT NULL,
            events TEXT NOT NULL DEFAULT '[]'
        )""",
    ],
    # --- миграция 7: журнал отчётов eval — прогоны и сравнения с метриками и интервалами (ADR-0025)
    [
        """CREATE TABLE IF NOT EXISTS eval_reports (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL DEFAULT 'run',
            dataset TEXT NOT NULL,
            dataset_hash TEXT NOT NULL DEFAULT '',
            reruns INTEGER NOT NULL DEFAULT 0,
            variants TEXT NOT NULL DEFAULT '[]',
            results TEXT NOT NULL DEFAULT '{}',
            summary TEXT NOT NULL DEFAULT '{}',
            comparison TEXT,
            fingerprint TEXT NOT NULL DEFAULT '{}',
            exhausted INTEGER NOT NULL DEFAULT 0,
            notes TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL
        )""",
    ],
    # --- миграция 8: пробная установка фреймворка — только на сессию оценки предложения (FR-FW-023)
    [
        "ALTER TABLE installations ADD COLUMN trial INTEGER NOT NULL DEFAULT 0",
    ],
]

APPEND_ONLY_TABLES: tuple[str, ...] = ("events", "audit", "exec_log", "usage_records", "decision_ledger")
