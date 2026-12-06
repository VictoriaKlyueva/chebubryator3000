"""Jira: изменение ↔ эпик, задача ↔ issue; исходящие переходы и комментарии — через аутбокс (FR-TEAM-011).

Чтение — поиск по JQL и карточка задачи инструментами агента. Идемпотентность создания: issue получает метку с ключом
предложения, и повтор сначала ищет issue по этой метке — дубля не будет. Переход в статус, где задача уже стоит,
и комментарий с тем же текстом считаются уже отправленными. Входящие события — административный вебхук с секретом
или опрос JQL; идентификатор доставки ``X-Atlassian-Webhook-Identifier`` гасит повторы (дедупликация).
"""

from __future__ import annotations

from typing import Any, Mapping

from chebubryator3000.core.connectors.base import Connector, ConnectorAction, ConnectorReadTool, ParsedEvent, window_minutes
from chebubryator3000.core.errors import ConnectorError
from chebubryator3000.core.http import basic_auth, bearer
from chebubryator3000.core.jsonutil import stable_hash
from chebubryator3000.core.risk import Effect
from chebubryator3000.core.timeutil import parse_iso
from chebubryator3000.core.tools.base import Tool

API = "/rest/api/2"
LABEL_PREFIX = "chebubryator3000-"
COMMENT_LIMIT = 20
TEXT_LIMIT = 2_000
BODY_LIMIT = 4_000
WEBHOOK_EVENTS = {"jira:issue_created": "issue_created", "jira:issue_updated": "issue_updated", "jira:issue_deleted": "issue_deleted", "comment_created": "comment_created", "comment_updated": "comment_updated", "comment_deleted": "comment_deleted"}


def _label(key: str) -> str:
    return LABEL_PREFIX + stable_hash(key, length=10)


def _epoch(value: Any) -> float | None:
    """Момент Jira → эпоха: ``2026-12-03T15:04:05.000+0300`` (без зоны — UTC); неразборчивое — ``None``."""
    if not value:
        return None
    try:
        return parse_iso(str(value))
    except ValueError:
        return None


class JiraConnector(Connector):
    name = "jira"
    actions = {
        "create_issue": ConnectorAction(
            "create_issue",
            Effect.ADDITIVE,
            "Создать задачу Jira (эпик, story, задача) — уходит через аутбокс после гейта",
            ("JIRA_TOKEN",),
            "jira_create_issue",
            {
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Ключ проекта Jira (например SDD)"},
                    "issue_type": {"type": "string", "description": "Тип задачи: Epic, Story, Task, Bug (по умолчанию Task)"},
                    "title": {"type": "string", "maxLength": 256},
                    "description": {"type": "string"},
                    "labels": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["project", "title"],
                "additionalProperties": False,
            },
        ),
        "transition": ConnectorAction(
            "transition",
            Effect.MODIFY,
            "Перевести задачу Jira в статус — уходит через аутбокс после гейта",
            ("JIRA_TOKEN",),
            "jira_transition",
            {"type": "object", "properties": {"issue": {"type": "string", "description": "Ключ задачи, например SDD-12"}, "to": {"type": "string", "description": "Целевой статус"}}, "required": ["issue", "to"], "additionalProperties": False},
        ),
        "comment": ConnectorAction(
            "comment",
            Effect.ADDITIVE,
            "Комментарий к задаче Jira — уходит через аутбокс после гейта",
            ("JIRA_TOKEN",),
            "jira_comment",
            {"type": "object", "properties": {"issue": {"type": "string"}, "body": {"type": "string"}}, "required": ["issue", "body"], "additionalProperties": False},
        ),
    }

    def url(self, path: str) -> str:
        base = self.context.setting("base_url").rstrip("/")
        if not base:
            raise ConnectorError("В config.yaml не задан адрес Jira: connectors.jira.base_url", code="connector.config")
        return base + ("" if path.startswith("/") else "/") + path

    def auth_headers(self) -> dict[str, str]:
        token = self.context.secret("JIRA_TOKEN")
        email = self.context.secrets.get("JIRA_EMAIL")
        return {"Authorization": basic_auth(email, token) if email else bearer(token)}

    def summary(self, issue: dict[str, Any], *, existed: bool = False) -> dict[str, Any]:
        """Карточка задачи для ответов и журнала: ключ, заголовок, статус, тип, ссылка."""
        fields = issue.get("fields") or {}
        key = str(issue.get("key") or "")
        return {"key": key, "id": issue.get("id"), "title": fields.get("summary"), "status": (fields.get("status") or {}).get("name"), "type": (fields.get("issuetype") or {}).get("name"), "url": self.url(f"/browse/{key}") if key else "", "existed": existed}

    def _project(self, payload: dict[str, Any]) -> str:
        project = str(payload.get("project") or self.context.setting("project"))
        if not project:
            raise ConnectorError("Не задан проект Jira: укажите project в шаге или connectors.jira.project", code="connector.payload")
        return project

    # --- запись (аутбокс) ------------------------------------------------------------------------------------------
    async def send(self, action: str, payload: dict[str, Any], *, idempotency_key: str) -> dict[str, Any]:
        return await getattr(self, f"_{action}")(payload, idempotency_key)

    async def _create_issue(self, payload: dict[str, Any], key: str) -> dict[str, Any]:
        label = _label(key)
        found = await self._search(f'labels = "{label}"', fields=("summary", "status", "issuetype"))
        if found:
            return {"key": found[0].get("key"), "id": found[0].get("id"), "existed": True}
        labels = [str(item) for item in payload.get("labels") or []]
        if label not in labels:
            labels.append(label)
        fields: dict[str, Any] = {
            "project": {"key": self._project(payload)},
            "issuetype": {"name": str(payload.get("issue_type") or self.context.setting("issue_type", "Task"))},
            "summary": str(payload.get("title") or "")[:255],
            "labels": labels,
        }
        if payload.get("description"):
            fields["description"] = str(payload["description"])
        data = await self._json("POST", f"{API}/issue", what="создание задачи Jira", json_body={"fields": fields}, headers={"Idempotency-Key": key})
        return {"key": data.get("key"), "id": data.get("id"), "existed": False}

    async def _transition(self, payload: dict[str, Any], key: str) -> dict[str, Any]:
        issue = str(payload.get("issue") or "")
        target = str(payload.get("to") or "")
        if not issue or not target:
            raise ConnectorError("В действии jira.transition нужны issue (ключ задачи) и to (статус)", code="connector.payload")
        current = await self._json("GET", f"{API}/issue/{issue}", what="задача Jira", params={"fields": "status"})
        status = str(((current.get("fields") or {}).get("status") or {}).get("name") or "")
        if status.casefold() == target.casefold():
            return {"key": issue, "issue_status": status, "existed": True}
        transitions = await self._json("GET", f"{API}/issue/{issue}/transitions", what="переходы задачи")
        chosen = next((item for item in transitions.get("transitions") or [] if str(item.get("name") or "").casefold() == target.casefold()), None)
        if chosen is None:
            raise ConnectorError(f"У задачи {issue} нет перехода в статус «{target}»", code="connector.payload")
        await self._call("POST", f"{API}/issue/{issue}/transitions", what="переход задачи", json_body={"id": chosen["id"]}, headers={"Idempotency-Key": key})
        return {"key": issue, "issue_status": target, "from_status": status}

    async def _comment(self, payload: dict[str, Any], key: str) -> dict[str, Any]:
        issue = str(payload.get("issue") or "")
        body = str(payload.get("body") or "")
        if not issue or not body:
            raise ConnectorError("В действии jira.comment нужны issue (ключ задачи) и body (текст)", code="connector.payload")
        comments = await self._json("GET", f"{API}/issue/{issue}/comment", what="комментарии задачи", params={"maxResults": 100, "orderBy": "-created"})
        for comment in (comments.get("comments") or [])[:20]:
            if str(comment.get("body") or "") == body:
                return {"key": issue, "id": comment.get("id"), "existed": True}
        data = await self._json("POST", f"{API}/issue/{issue}/comment", what="комментарий Jira", json_body={"body": body}, headers={"Idempotency-Key": key})
        return {"key": issue, "id": data.get("id")}

    # --- чтение (инструменты агента и поиск по ключу) --------------------------------------------------------------
    async def _search(self, jql: str, fields: tuple[str, ...] = ("summary", "status", "issuetype"), limit: int = 20) -> list[dict[str, Any]]:
        data = await self._json("POST", f"{API}/search", what="поиск JQL", json_body={"jql": jql, "maxResults": limit, "fields": list(fields)})
        return list(data.get("issues") or [])

    # --- входящие события (вебхук и опрос JQL) ----------------------------------------------------------------------
    def webhook_event(self, payload: dict[str, Any], headers: Mapping[str, str] | None) -> ParsedEvent | None:
        """Вебхук Jira → событие: ``issue_created``/``issue_updated``/``comment_created``…; прочее — ``other:<имя>``.
        Идентификатор строится из содержимого — ключ задачи с отметкой времени или номером комментария: повторная
        доставка (тот же ``X-Atlassian-Webhook-Identifier``) и опрос того же изменения дают один и тот же ключ."""
        name = str(payload.get("webhookEvent") or "")
        kind = WEBHOOK_EVENTS.get(name, f"other:{name.removeprefix('jira:') or 'unknown'}")
        issue = payload.get("issue") or {}
        fields = issue.get("fields") or {}
        comment = payload.get("comment")
        key = str(issue.get("key") or "")
        data = {"key": key, "id": issue.get("id"), "title": fields.get("summary"), "url": self.url(f"/browse/{key}") if key else "", "author": (payload.get("user") or {}).get("displayName"), "status": (fields.get("status") or {}).get("name")}
        if comment is not None:
            data["body"] = str(comment.get("body") or "")[:BODY_LIMIT]
        elif name == "jira:issue_updated" and payload.get("changelog"):
            data["body"] = "; ".join(f"{item.get('field')}: {item.get('fromString') or '—'} → {item.get('toString') or '—'}" for item in payload["changelog"].get("items") or [])
        identity = f"{key}:comment:{comment.get('id')}" if comment is not None and key else f"{key}:{fields.get('updated')}"
        return identity if key else stable_hash([name, payload], length=16), kind, data

    async def triggers(self, since: str, *, filter: str = "") -> list[ParsedEvent]:
        """Задачи, изменённые с ``since`` (JQL ``updated >= -N m`` — относительная дата не зависит от пояса сервера):
        созданные за период — ``issue_created``, остальные — ``issue_updated``."""
        project = self.context.setting("project")
        scope = filter or (f'project = "{project}"' if project else "")
        jql = f"{scope} AND updated >= -{window_minutes(since)}m" if scope else f"updated >= -{window_minutes(since)}m"
        issues = await self._search(f"{jql} ORDER BY updated ASC", fields=("summary", "status", "created", "updated"), limit=100)
        found: list[ParsedEvent] = []
        for issue in issues:
            fields = issue.get("fields") or {}
            key = str(issue.get("key") or "")
            created = _epoch(fields.get("created"))
            kind = "issue_created" if created is not None and created >= parse_iso(since) else "issue_updated"
            data = {"key": key, "id": issue.get("id"), "title": fields.get("summary"), "url": self.url(f"/browse/{key}") if key else "", "status": (fields.get("status") or {}).get("name")}
            found.append((f"{key}:{fields.get('updated')}", kind, data))
        return found

    def tools(self) -> list[Tool]:
        host = self.host()
        return [
            ConnectorReadTool(
                self.name,
                "jira_search",
                "Найти задачи Jira по JQL: ключ, заголовок, статус, тип.",
                {"type": "object", "properties": {"jql": {"type": "string", "description": "Например: project = SDD AND status = Done ORDER BY updated DESC"}, "limit": {"type": "integer", "minimum": 1, "maximum": 50}}, "required": ["jql"], "additionalProperties": False},
                self.search,
                host_name=host,
            ),
            ConnectorReadTool(
                self.name,
                "jira_get_issue",
                "Задача Jira: описание, статус, исполнитель и последние комментарии.",
                {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"], "additionalProperties": False},
                self.get_issue,
                host_name=host,
            ),
        ]

    async def search(self, args: dict[str, Any]) -> Any:
        issues = await self._search(str(args["jql"]), limit=int(args.get("limit") or 20))
        return {"total": len(issues), "issues": [self.summary(issue) for issue in issues]}

    async def get_issue(self, args: dict[str, Any]) -> Any:
        key = str(args.get("key") or "")
        data = await self._json("GET", f"{API}/issue/{key}", what="задача Jira", params={"fields": "summary,status,issuetype,assignee,description,comment", "expand": "renderedFields"})
        fields = data.get("fields") or {}
        comments = [{"author": (comment.get("author") or {}).get("displayName"), "body": str(comment.get("body") or "")[:TEXT_LIMIT], "created": comment.get("created")} for comment in (fields.get("comment") or {}).get("comments") or []][-COMMENT_LIMIT:]
        return {
            **self.summary(data),
            "assignee": (fields.get("assignee") or {}).get("displayName"),
            "description": str(fields.get("description") or "")[:TEXT_LIMIT],
            "comments": comments,
        }

__all__ = ["API", "LABEL_PREFIX", "WEBHOOK_EVENTS", "JiraConnector"]
