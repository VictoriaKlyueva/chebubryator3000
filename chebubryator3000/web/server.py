"""Веб-адаптер «chebubryator3000» (FR-UI-014, ADR-0016): HTTP + SSE в процессе ядра, страница без сборки фронтенда.

Адреса ``/api/…`` — команды и события того же контракта, что и ``CoreApi``: по ним ходится браузер (JavaScript
страницы) и тонкие клиенты (``RemoteCore`` в CLI и headless). Доступ — по токену из ``endpoint.json``; без токена
остаются только здоровье, сама страница и её статические файлы (данных в них нет) и вебхуки внешних систем (их
проверяет подпись).

Статика (``/static/…``) — обычные файлы пакета: таблица стилей, ES-модули, значок; сборки, Node и новых пакетов нет
(NFR-014). Страница и статика уходят с Content Security Policy: скрипты и стили только свои, без inline (FR-UI-018).
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import mimetypes
import os
from pathlib import Path
from typing import Any

from aiohttp import web

from chebubryator3000 import NAME, __version__
from chebubryator3000.core.api import CoreApi
from chebubryator3000.core.errors import Chebubryator3000Error, ConfigError, HumanOnly, InvalidTransition, NotFound, PolicyAskRequired, PolicyDenied, ValidationError
from chebubryator3000.core.jsonutil import json_dumps
from chebubryator3000.web.page import HTML

MAX_BODY = 4 * 1024 * 1024
MAX_FILE = 32 * 1024 * 1024
PUBLIC = ("/", "/health", "/favicon.ico")
STATIC_PREFIX = "/static/"
# Ключ разобранного тела запроса: типизированный (aiohttp 3.13 и новее) или строковый — на старых версиях без него не обойтись
BODY: Any = web.RequestKey("body", dict) if hasattr(web, "RequestKey") else "body"
STATIC_DIR = Path(__file__).resolve().parent / "static"
CONTENT_TYPES = {".html": "text/html", ".css": "text/css", ".js": "text/javascript", ".json": "application/json", ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon", ".woff2": "font/woff2", ".map": "application/json"}  # типы заданы явно: реестр Windows даёт .js не тот тип, а модулям нужен JavaScript
PAGE_CSP = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; connect-src 'self'; font-src 'self'; object-src 'none'; frame-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
INLINE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "application/pdf"}  # остальное (в т. ч. HTML/SVG из рабочей области) — только как вложение
CLIENT_ERRORS = (ValidationError, ConfigError, InvalidTransition, ValueError, KeyError, TypeError)  # KeyError/TypeError — не хватает обязательного аргумента: ошибка запроса, а не ядра
FORBIDDEN = (HumanOnly, PolicyDenied, PolicyAskRequired)


def error_status(exc: BaseException) -> int:
    if isinstance(exc, NotFound):
        return 404
    if isinstance(exc, CLIENT_ERRORS):
        return 400
    if isinstance(exc, FORBIDDEN):
        return 403
    if isinstance(exc, Chebubryator3000Error):
        return 409
    return 500


def error_body(exc: BaseException) -> dict[str, Any]:
    body = exc.to_dict() if isinstance(exc, Chebubryator3000Error) else {"code": "internal", "message": f"Внутренняя ошибка: {type(exc).__name__}: {exc}", "details": {}}
    return {"error": body}


def _flag(request: web.Request, name: str) -> bool:
    return str(request.query.get(name, "")).lower() in ("1", "true", "yes")


def _maybe_flag(request: web.Request, name: str) -> bool | None:
    return _flag(request, name) if name in request.query else None


def _int(request: web.Request, name: str, default: int = 0) -> int:
    try:
        return int(request.query.get(name, default))
    except ValueError:
        return default


class Adapter:
    """Маршруты поверх ``CoreApi``: один метод — одна строка, без состояния."""

    def __init__(self, api: CoreApi, *, token: str, on_shutdown: Any = None) -> None:
        self.api = api
        self.token = token
        self.on_shutdown = on_shutdown
        self.app = web.Application(middlewares=[self.guard])
        self._routes()

    @web.middleware
    async def guard(self, request: web.Request, handler: Any) -> web.StreamResponse:
        path = request.path
        try:
            if path in PUBLIC or path.startswith("/hooks/") or path.startswith(STATIC_PREFIX):
                return await handler(request)
            given = request.headers.get("Authorization", "").removeprefix("Bearer ").strip() or str(request.query.get("token") or "")
            if not self.token or given != self.token:
                return web.json_response({"error": {"code": "auth.required", "message": "Нужен токен ядра — он в ~/.chebubryator3000/run/endpoint.json", "details": {}}}, status=401)
            if (request.content_length or 0) > MAX_BODY:
                return web.json_response(error_body(ValidationError(f"Тело запроса больше {MAX_BODY} байт", code="request.too-large")), status=413, dumps=json_dumps)
            if request.method in ("POST", "PUT", "PATCH", "DELETE") and not path.endswith("/files"):
                await self.body(request)  # разбор один раз: обработчики читают request[BODY]
            return await handler(request)
        except web.HTTPException as exc:
            return web.json_response({"error": {"code": f"http.{exc.status}", "message": exc.reason or "Ошибка запроса", "details": {}}}, status=exc.status, dumps=json_dumps)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - падение обработчика не должно ронять ядро
            return web.json_response(error_body(exc), status=error_status(exc), dumps=json_dumps)

    def _add(self, method: str, path: str, handler: Any) -> None:
        """Параметры пути (``{sid}``…) передаются обработчику именованными аргументами — aiohttp 3.13 зовёт его только с запросом."""
        names = list(inspect.signature(handler).parameters)[1:]
        if not names:
            self.app.router.add_route(method, path, handler)
            return

        async def bound(request: web.Request) -> web.StreamResponse:
            return await handler(request, **{name: request.match_info[name] for name in names})

        self.app.router.add_route(method, path, bound)

    def _routes(self) -> None:
        add = self._add
        s = "/api/sessions/{sid}"
        add("GET", "/health", self.health)
        add("GET", "/", self.page)
        add("GET", "/favicon.ico", lambda r: self.static(r, "favicon.ico"))
        add("GET", STATIC_PREFIX + "{path:.+}", self.static)
        add("GET", "/api/events", self.events)
        add("GET", "/api/admin/manifest", lambda r: self.json(self.api.manifest()))  # формы всех операций ядра (FR-UI-018)
        add("GET", "/api/status", lambda r: self.json(self.api.status(wait=_flag(r, "wait"))))
        add("GET", "/api/dashboard", lambda r: self.json(self.api.dashboard(days=_int(r, "days", 7), project_id=r.query.get("project_id") or None)))
        add("GET", "/api/sessions", lambda r: self.json(self.api.list_sessions(status=r.query.get("status"), limit=_int(r, "limit", 50), project_id=r.query.get("project_id") or None)))
        add("POST", "/api/sessions", self.session_create)
        add("GET", s, lambda r, sid: self.json(self.api.get_session(sid)))
        add("POST", s + "/mode", lambda r, sid: self.json(self.api.set_mode(sid, (r[BODY].get("mode") or "default"), interface=r[BODY].get("interface") or "web")))
        add("POST", s + "/close", lambda r, sid: self.json(self.api.close_session(sid)))
        add("GET", s + "/history", lambda r, sid: self.json(self.api.history(sid, after=_int(r, "after"), types=tuple(r.query.getall("types", [])) or None, limit=_int(r, "limit") or None, raw=_flag(r, "raw"))))
        add("GET", s + "/events", self.session_events)
        add("POST", s + "/messages", lambda r, sid: self.json(self.api.submit_message(sid, str(r[BODY].get("text") or ""), interface=r[BODY].get("interface") or "web", task_id=r[BODY].get("task_id"), resume_run_id=r[BODY].get("resume_run_id"), profile=r[BODY].get("profile"), alias=r[BODY].get("alias"), attachments=r[BODY].get("attachments"), meta=r[BODY].get("meta"), queue=bool(r[BODY].get("queue", False)))))
        add("GET", s + "/queue", lambda r, sid: self.json(self.api.queued(sid)))
        add("GET", s + "/export", lambda r, sid: self.json(self.api.export(sid)))
        add("GET", s + "/queue/{qid}", lambda r, sid, qid: self.json(self.api.queue_status(sid, qid)))
        add("GET", s + "/runs/active", self.active_run)
        add("GET", s + "/turns", lambda r, sid: self.json(self.api.turns(sid)))
        add("POST", s + "/rewind", lambda r, sid: self.json(self.api.rewind(sid, int(r[BODY].get("turns") or 1))))
        add("POST", s + "/retry", lambda r, sid: self.json(self.api.retry(sid, interface=r[BODY].get("interface") or "web")))
        add("POST", s + "/branch", lambda r, sid: self.json(self.api.branch(sid, int(r[BODY].get("turns") or 0), title=str(r[BODY].get("title") or ""))))
        add("POST", s + "/restore", lambda r, sid: self.json(self.api.restore(sid, str(r[BODY].get("snapshot_id") or ""))))
        add("GET", s + "/why", lambda r, sid: self.json(self.api.why(sid, run_id=r.query.get("run_id") or None)))
        add("GET", s + "/rules", lambda r, sid: self.json(self.api.rules(sid, tool=r.query.get("tool") or None)))
        add("GET", s + "/interactions", lambda r, sid: self.json(self.api.interactions(sid, limit=_int(r, "limit", 100))))
        add("GET", s + "/files", self.file)
        add("PUT", s + "/files", self.upload)
        add("GET", "/api/runs/{rid}", lambda r, rid: self.json(self.api.wait_run(rid)))
        add("POST", "/api/runs/{rid}/wait", lambda r, rid: self.json(self.api.wait_run(rid, timeout_s=r[BODY].get("timeout_s"))))
        add("POST", "/api/runs/{rid}/steer", lambda r, rid: self.json(self.api.steer(rid, str(r[BODY].get("text") or ""), interface=r[BODY].get("interface") or "web")))
        add("POST", "/api/runs/{rid}/cancel", lambda r, rid: self.json(self.api.cancel_run(rid, interface=r[BODY].get("interface") or "web")))
        add("GET", "/api/pending", lambda r: self.json(self.api.pending(r.query.get("session_id") or None)))
        add("GET", "/api/interactions/wait", lambda r: self.json(self.api.wait_pending(r.query.get("session_id") or None, timeout_s=float(r.query.get("timeout_s") or 30.0))))
        add("POST", "/api/interactions/{iid}/answer", lambda r, iid: self.json(self.api.answer(iid, dict(r[BODY].get("answer") or {}), interface=r[BODY].get("interface") or "web")))
        add("POST", "/api/interactions/{iid}/approve", lambda r, iid: self.json(self.api.approve(iid, str(r[BODY].get("decision") or "deny"), comment=str(r[BODY].get("comment") or ""), interface=r[BODY].get("interface") or "web")))
        add("GET", "/api/tasks", lambda r: self.json(self.api.list_tasks(status=r.query.get("status"), project_id=r.query.get("project_id") or None, kind=r.query.get("kind"), limit=_int(r, "limit", 100), hidden=_flag(r, "hidden"), assignee=r.query.get("assignee") or None)))
        add("POST", "/api/tasks/{tid}/update", lambda r, tid: self.json(self.api.update_task(tid, **(r[BODY] or {}))))
        add("GET", "/api/tasks/{tid}/export", lambda r, tid: self.json(self.api.export(task_id=tid)))
        add("POST", "/api/tasks", self.task_create)
        add("GET", "/api/tasks/{tid}", lambda r, tid: self.json(self.api.get_task(tid)))
        add("POST", "/api/tasks/{tid}/transition", lambda r, tid: self.json(self.api.transition_task(tid, str(r[BODY].get("target") or ""), reason=str(r[BODY].get("reason") or ""), session_id=str(r[BODY].get("session_id") or ""))))
        add("POST", "/api/tasks/{tid}/comments", lambda r, tid: self.json(self.api.comment_task(tid, str(r[BODY].get("body") or ""))))
        add("GET", "/api/board", lambda r: self.json(self.api.board(r.query.get("project_id") or None)))
        add("GET", "/api/notifications", lambda r: self.json(self.api.notifications(unread=_maybe_flag(r, "unread"), kind=r.query.get("kind") or None, limit=_int(r, "limit", 50))))
        add("POST", "/api/notifications/read", lambda r: self.json(self.api.mark_read(list(r[BODY]["ids"]) if r[BODY].get("ids") else None)))
        add("POST", "/api/notifications", lambda r: self.json(self.api.notify(str(r[BODY].get("kind") or "info"), str(r[BODY].get("text") or ""), session_id=r[BODY].get("session_id"))))
        add("GET", "/api/frameworks", lambda r: self.json(self.api.frameworks(r.query.get("session_id") or None)))
        add("POST", "/api/frameworks/{fid}/install", lambda r, fid: self.json(self.api.install_framework(fid, scope=str(r[BODY].get("scope") or "session"), scope_ref=str(r[BODY].get("scope_ref") or ""), params=r[BODY].get("params"))))
        add("POST", "/api/installations/{iid}/delete", lambda r, iid: self.json(self.api.uninstall_framework(iid)))
        add("POST", "/api/frameworks/{fid}/activate", lambda r, fid: self.json(self.api.activate_framework(fid)))
        add("GET", "/api/projects", lambda r: self.json(self.api.projects()))
        add("POST", "/api/projects/trust", lambda r: self.json(self.api.trust_project(str(r[BODY].get("root") or ""), bool(r[BODY].get("trusted", True)))))
        add("GET", "/api/jobs", lambda r: self.json(self.api.jobs(kind=r.query.get("kind"), only_enabled=_flag(r, "only_enabled"))))
        add("POST", "/api/jobs/{jid}/run", lambda r, jid: self.json(self.api.run_job(jid)))
        add("POST", "/api/jobs/{jid}/enabled", lambda r, jid: self.json(self.api.set_job_enabled(jid, bool(r[BODY].get("enabled", True)))))
        add("GET", "/api/audit", lambda r: self.json(self.api.audit(action=r.query.get("action") or None, limit=_int(r, "limit", 100))))
        add("GET", "/api/traces", lambda r: self.json(self.api.traces(trace_id=r.query.get("trace_id") or None, limit=_int(r, "limit", 50))))
        add("GET", "/api/traces/view", lambda r: self.json(self.api.trace_view(r.query.get("trace_id") or "")))
        add("GET", "/api/secrets", lambda r: self.json(self.api.secrets()))
        add("GET", "/api/automaton", lambda r: self.json(self.api.automaton_table()))
        add("POST", "/api/shutdown", self.shutdown)
        add("POST", "/api/admin/{domain}/{operation}", lambda r, domain, operation: self.json(self.api.admin(domain, operation, dict(r[BODY].get("args") if isinstance(r[BODY].get("args"), dict) else r[BODY]))))
        # вебхуки — вход для внешних систем; собственные каналы (Telegram, голос, e-mail — FR-UI-009) — позже, по решению владельца
        add("POST", "/hooks/{source}", self.hook)

    # --- ответ ------------------------------------------------------------------------------------------------------------

    async def json(self, awaitable: Any) -> web.Response:
        return web.json_response(await awaitable, dumps=json_dumps)

    async def body(self, request: web.Request) -> dict[str, Any]:
        data = await request.json() if request.content_type in ("application/json", "text/json") or request.content_type.endswith("+json") else {}
        if not isinstance(data, dict):
            raise ValidationError("Тело запроса должно быть объектом JSON", code="request.body")
        request[BODY] = data
        return data

    async def stream(self, request: web.Request, events: Any) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        await response.prepare(request)
        async for event in events:
            await response.write(f"event: {event.get('type') or 'event'}\ndata: {json_dumps(event)}\n\n".encode("utf-8"))
        await response.write(b"event: eof\ndata: {\"type\": \"eof\"}\n\n")
        return response

    # --- обработчики ------------------------------------------------------------------------------------------------------

    async def health(self, request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "name": NAME, "version": __version__, "pid": os.getpid()}, dumps=json_dumps)

    async def page(self, request: web.Request) -> web.Response:
        return web.Response(text=HTML, content_type="text/html", headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Content-Security-Policy": PAGE_CSP})

    async def static(self, request: web.Request, path: str = "") -> web.Response:
        """Файл статики из каталога пакета. Путь не выходит за него (FR-UI-018): остальное — «не найдено»."""
        target = static_file(path)
        data = target.read_bytes()
        etag = '"' + hashlib.sha256(data).hexdigest()[:20] + '"'
        headers = {"Cache-Control": "no-cache", "ETag": etag, "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"}
        if request.headers.get("If-None-Match") == etag:
            return web.Response(status=304, headers=headers)
        return web.Response(body=data, content_type=CONTENT_TYPES.get(target.suffix, "application/octet-stream"), charset="utf-8" if target.suffix in (".html", ".css", ".js", ".json", ".svg") else None, headers=headers)

    async def events(self, request: web.Request) -> web.StreamResponse:
        """Общая лента: всё живое (уведомления, запросы, завершения ходов) — для панели и пересоединения после обрыва."""
        return await self.stream(request, self.api.stream(None, after=_int(request, "after"), keepalive_s=15.0))

    async def session_events(self, request: web.Request) -> web.StreamResponse:
        return await self.stream(request, self.api.stream(request.match_info["sid"], after=_int(request, "after"), run_id=request.query.get("run_id") or None))

    async def session_create(self, request: web.Request) -> web.Response:
        body = await self.body(request)
        return await self.json(self.api.create_session(cwd=str(body.get("cwd") or ""), title=str(body.get("title") or ""), interface=str(body.get("interface") or "web"), mode=str(body.get("mode") or "default"), task_id=body.get("task_id")))

    async def active_run(self, request: web.Request) -> web.Response:
        return await self.json(self.api.active_run(request.match_info["sid"]))

    async def task_create(self, request: web.Request) -> web.Response:
        body = await self.body(request)
        return await self.json(self.api.create_task(str(body.get("goal") or ""), title=str(body.get("title") or ""), kind=str(body.get("kind") or "free_request"), session_id=str(body.get("session_id") or ""), project_id=body.get("project_id"), description=str(body.get("description") or ""), priority=body.get("priority"), hidden=bool(body.get("hidden", False)), assignee=str(body.get("assignee") or ""), parent=str(body.get("parent") or ""), role=str(body.get("role") or "")))

    async def shutdown(self, request: web.Request) -> web.Response:
        if self.on_shutdown is None:
            raise NotFound("Эта сборка ядра не останавливается по HTTP", code="shutdown.unsupported")
        self.on_shutdown()
        return web.json_response({"stopping": True}, dumps=json_dumps)

    async def hook(self, request: web.Request) -> web.Response:
        """Вебхук внешней системы: подпись проверяет триггер, без секрета вебхук считается выключенным (FR-AST-005)."""
        triggers = self.api.core.triggers
        if triggers is None:
            raise NotFound("Триггеры выключены", code="trigger.disabled")
        return web.json_response(await triggers.webhook(request.match_info["source"], dict(request.headers), await request.read()), dumps=json_dumps)

    async def file(self, request: web.Request) -> web.StreamResponse:
        """Файл из рабочей области сессии — отчёты, картинки, diff (FR-UI-007). Путь не выходит за папку сессии;
        всё, кроме картинок и PDF, отдаётся вложением: HTML из рабочей области не исполнится на адресе интерфейса."""
        session = self.api.core.sessions.require(request.match_info["sid"])
        root = Path(session.cwd or ".").resolve()
        target = (root / str(request.query.get("path") or "")).resolve()
        if not target.is_relative_to(root) or not target.is_file() or target.stat().st_size > MAX_FILE:
            raise NotFound("Файл не найден в рабочей области сессии", code="file.missing")
        kind = mimetypes.guess_type(target.name)[0] or ""
        inline = kind in INLINE_TYPES and request.query.get("download") != "1"
        return web.FileResponse(target, headers={"Content-Type": kind if inline else "application/octet-stream", "Content-Disposition": ("inline" if inline else "attachment") + f'; filename="{target.name}"', "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox"})

    async def upload(self, request: web.Request) -> web.Response:
        """Вложение от человека → папка входящих рабочей области; агент прочитает его инструментами."""
        session = self.api.core.sessions.require(request.match_info["sid"])
        name = Path(str(request.query.get("name") or "attachment.bin")).name
        data = await request.read()
        if len(data) > MAX_FILE:
            raise ValidationError(f"Файл больше {MAX_FILE} байт", code="file.too-large")
        folder = Path(session.cwd or ".") / ".chebubryator3000" / "inbox"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(data)
        return web.json_response({"path": f".chebubryator3000/inbox/{name}", "bytes": len(data)}, dumps=json_dumps)


def static_file(path: str) -> Path:
    """Файл статики по относительному пути; ``..``, абсолютный путь и отсутствующий файл — «не найдено»."""
    target = (STATIC_DIR / path).resolve()
    if not target.is_relative_to(STATIC_DIR) or not target.is_file() or target.suffix not in CONTENT_TYPES:
        raise NotFound("Статический файл не найден", code="static.missing")
    return target


def create_app(api: CoreApi, *, token: str, on_shutdown: Any = None) -> web.Application:
    return Adapter(api, token=token, on_shutdown=on_shutdown).app


__all__ = ["Adapter", "create_app", "error_status", "static_file"]
