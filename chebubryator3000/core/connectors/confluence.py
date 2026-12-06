"""Confluence: страница возможности с проверкой версии; метки и поиск через v1 / CQL (FR-TEAM-012).

Публикация — upsert: страница ищется по названию в пространстве и обновляется с номером версии на единицу больше
текущей. Если кто-то успел поправить страницу между чтением и записью, Confluence отвечает 409 — аутбокс превращает
это в задачу человеку: чужая правка не затирается (ADR-0023). Повторная публикация того же текста версию не поднимает.
Входящие события — опрос по CQL: правки страниц попадают в ядро задачами или уведомлениями (FR-TEAM-011).
"""

from __future__ import annotations

from typing import Any

from chebubryator3000.core.connectors.base import Connector, ConnectorAction, ConnectorReadTool, ParsedEvent, window_minutes
from chebubryator3000.core.errors import ConnectorError
from chebubryator3000.core.http import basic_auth, bearer
from chebubryator3000.core.risk import Effect
from chebubryator3000.core.tools.base import Tool

API = "/rest/api"
BODY_LIMIT = 20_000
REPRESENTATIONS: tuple[str, ...] = ("wiki", "storage")


class ConfluenceConnector(Connector):
    name = "confluence"
    actions = {
        "upsert_page": ConnectorAction(
            "upsert_page",
            Effect.MODIFY,
            "Создать или обновить страницу Confluence по названию в пространстве — уходит через аутбокс после гейта",
            ("CONFLUENCE_TOKEN",),
            "confluence_upsert_page",
            {
                "type": "object",
                "properties": {
                    "space": {"type": "string", "description": "Ключ пространства, например SDD"},
                    "title": {"type": "string", "maxLength": 256},
                    "body": {"type": "string", "description": "Текст страницы"},
                    "representation": {"type": "string", "enum": ["wiki", "storage"], "description": "Разметка текста: wiki (по умолчанию) или storage (XHTML)"},
                    "message": {"type": "string", "description": "Комментарий версии (до 255 знаков)"},
                },
                "required": ["title", "body"],
                "additionalProperties": False,
            },
        ),
    }

    def url(self, path: str) -> str:
        base = self.context.setting("base_url").rstrip("/")
        if not base:
            raise ConnectorError("В config.yaml не задан адрес Confluence: connectors.confluence.base_url", code="connector.config")
        return base + ("" if path.startswith("/") else "/") + path

    def auth_headers(self) -> dict[str, str]:
        token = self.context.secret("CONFLUENCE_TOKEN")
        email = self.context.secrets.get("CONFLUENCE_EMAIL")
        return {"Authorization": basic_auth(email, token) if email else bearer(token)}

    # --- запись (аутбокс) ------------------------------------------------------------------------------------------
    async def send(self, action: str, payload: dict[str, Any], *, idempotency_key: str) -> dict[str, Any]:
        return await self._upsert_page(payload, idempotency_key)

    async def _upsert_page(self, payload: dict[str, Any], key: str) -> dict[str, Any]:
        space = str(payload.get("space") or self.context.setting("space"))
        title = str(payload.get("title") or "").strip()
        body = str(payload.get("body") or "")
        representation = str(payload.get("representation") or self.context.setting("representation", "wiki"))
        if representation not in REPRESENTATIONS:
            raise ConnectorError(f"Неизвестная разметка «{representation}»: wiki или storage", code="connector.payload")
        if not (space and title):
            raise ConnectorError("Для страницы Confluence нужны пространство (space) и заголовок (title)", code="connector.payload")
        content = {representation: {"value": body, "representation": representation}}
        message = str(payload.get("message") or f"chebubryator3000 {key}")[:255]
        existing = await self._find(space, title)
        if existing is None:
            data = await self._json(
                "POST",
                f"{API}/content",
                what="создание страницы Confluence",
                json_body={"type": "page", "title": title, "space": {"key": space}, "body": content, "version": {"message": message}},
                headers={"Idempotency-Key": key},
            )
            return self._summary(data, space, created=True)
        current = int(((existing.get("version") or {}).get("number")) or 0)
        if self._same_text(existing, representation, body):
            return {**self._summary(existing, space), "existed": True}
        data = await self._json(
            "PUT",
            f"{API}/content/{existing['id']}",
            what="обновление страницы Confluence",  # 409: версию кто-то уже поднял — конфликт уходит человеку
            json_body={"id": existing["id"], "type": "page", "title": title, "body": content, "version": {"number": current + 1, "message": message}},
            headers={"Idempotency-Key": key},
        )
        return self._summary(data, space)

    async def _find(self, space: str, title: str) -> dict[str, Any] | None:
        data = await self._json("GET", f"{API}/content", what="поиск страницы Confluence", params={"spaceKey": space, "title": title[:250], "status": "current", "expand": "body.storage,body.wiki,version,_links"})
        results = data.get("results") or []
        return results[0] if results else None

    @staticmethod
    def _same_text(page: dict[str, Any], representation: str, body: str) -> bool:
        """Страница уже содержит этот текст — повтор публикации ничего не меняет."""
        stored = ((page.get("body") or {}).get(representation) or {}).get("value")
        return stored is not None and str(stored).replace("\r\n", "\n").strip() == body.replace("\r\n", "\n").strip()

    def _summary(self, page: dict[str, Any], space: str, *, created: bool = False) -> dict[str, Any]:
        link = ((page.get("_links") or {}).get("webui") or "")
        return {"id": page.get("id"), "key": str(page.get("id")), "title": page.get("title"), "space": ((page.get("space") or {}).get("key") or space), "version": ((page.get("version") or {}).get("number")), "url": self.url(link) if link else "", "created": created}

    # --- чтение (инструменты агента) -------------------------------------------------------------------------------
    def tools(self) -> list[Tool]:
        host = self.host()
        return [
            ConnectorReadTool(
                self.name,
                "confluence_search",
                "Найти страницы Confluence по CQL: идентификатор, заголовок, пространство, версия.",
                {"type": "object", "properties": {"cql": {"type": "string", "description": "Например: space = SDD and text ~ \"аутентификация\""}, "limit": {"type": "integer", "minimum": 1, "maximum": 50}}, "required": ["cql"], "additionalProperties": False},
                self.search,
                host_name=host,
            ),
            ConnectorReadTool(
                self.name,
                "confluence_get_page",
                "Страница Confluence: текст (storage/XHTML, обрезан), версия, автор последней правки.",
                {"type": "object", "properties": {"id": {"type": "string", "description": "Идентификатор страницы"}}, "required": ["id"], "additionalProperties": False},
                self.get_page,
                host_name=host,
            ),
        ]

    async def search(self, args: dict[str, Any]) -> Any:
        data = await self._json("GET", f"{API}/content/search", what="поиск CQL", params={"cql": str(args["cql"]), "limit": int(args.get("limit") or 20), "expand": "version,space"})
        return {"results": [{"id": page.get("id"), "title": page.get("title"), "space": (page.get("space") or {}).get("key"), "version": (page.get("version") or {}).get("number")} for page in data.get("results") or []]}

    # --- входящие события (опрос CQL: публичного REST API вебхуков во v2 нет) ------------------------------------------
    async def triggers(self, since: str, *, filter: str = "") -> list[ParsedEvent]:
        """Страницы, изменённые с ``since`` (CQL ``lastmodified >= now("-N m")``): ``page_updated`` — одно событие на версию."""
        scope = f"{filter} AND " if filter else ""
        data = await self._json("GET", f"{API}/content/search", what="опрос изменений", params={"cql": f'{scope}type = page AND lastmodified >= now("-{window_minutes(since)}m") ORDER BY lastmodified ASC', "limit": 50, "expand": "version,space"})
        found: list[ParsedEvent] = []
        for page in data.get("results") or []:
            version = page.get("version") or {}
            summary = self._summary(page, "")
            found.append((f"{page.get('id')}:{version.get('number')}", "page_updated", {**summary, "key": str(page.get("id")), "author": (version.get("by") or {}).get("displayName"), "updated": version.get("when")}))
        return found

    async def get_page(self, args: dict[str, Any]) -> Any:
        page_id = str(args.get("id") or "")
        data = await self._json("GET", f"{API}/content/{page_id}", what="страница Confluence", params={"expand": "body.storage,version,space,history"})
        version = data.get("version") or {}
        text = str(((data.get("body") or {}).get("storage") or {}).get("value") or "")
        return {
            **self._summary(data, ""),
            "author": (version.get("by") or {}).get("displayName"),
            "updated": version.get("when"),
            "created": ((data.get("history") or {}).get("createdDate")),
            "body": text[:BODY_LIMIT],
            "truncated": len(text) > BODY_LIMIT,
        }


__all__ = ["API", "REPRESENTATIONS", "ConfluenceConnector"]
