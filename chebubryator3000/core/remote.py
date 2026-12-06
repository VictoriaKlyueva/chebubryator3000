"""RemoteCore — тонкий клиент демона (ADR-0002): те же методы, что у ``CoreApi``, но через HTTP к работающему ядру.

CLI, headless и ACP не знают, далеко ли ядро: адрес и токен берутся из ``~/.chebubryator3000/run/endpoint.json``. Поток
событий читается из SSE; ошибки ядра возвращаются как те же исключения с теми же кодами.
"""

from __future__ import annotations

import json
from typing import Any

import aiohttp

from chebubryator3000.core.errors import Chebubryator3000Error, HumanOnly, NotFound, PolicyDenied, ValidationError

LONG_S = 24 * 3600.0  # ожидание конца хода без явного таймаута не должно обрываться клиентом


def error_of(status: int, data: Any) -> Chebubryator3000Error:
    """Ошибка ядра, пришедшая по HTTP, — обратно исключением с тем же кодом."""
    body = data.get("error") if isinstance(data, dict) else None
    body = body if isinstance(body, dict) else {}
    message = str(body.get("message") or f"Ядро ответило {status}")
    code = str(body.get("code") or f"http.{status}")
    details = dict(body.get("details") or {})
    if status == 404:
        return NotFound(message, code=code, details=details)
    if status == 400 or status == 413:
        return ValidationError(message, code=code, details=details)
    if status == 403:
        return HumanOnly(message, code=code, details=details) if code == "policy.human-only" else PolicyDenied(message, code=code, details=details)
    return Chebubryator3000Error(message, code=code, details=details)


class RemoteCore:
    def __init__(self, url: str, token: str, *, session: aiohttp.ClientSession | None = None, timeout_s: float = 30.0) -> None:
        self.url = url.rstrip("/")
        self.token = token
        self.timeout = aiohttp.ClientTimeout(total=timeout_s)
        self._session = session

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    def _client(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._session = aiohttp.ClientSession(headers={"Authorization": f"Bearer {self.token}"}, timeout=self.timeout)
        return self._session

    async def _call(self, method: str, path: str, *, params: dict[str, Any] | None = None, body: Any = None, timeout_s: float | None = None) -> Any:
        options: dict[str, Any] = {"params": {key: value for key, value in (params or {}).items() if value is not None}}
        if timeout_s is not None:
            options["timeout"] = aiohttp.ClientTimeout(total=timeout_s)
        if body is not None:
            options["json"] = body
        async with self._client().request(method, self.url + path, **options) as response:
            data = await response.json(content_type=None)
            if response.status >= 400:
                raise error_of(response.status, data)
            return data

    async def _get(self, path: str, **params: Any) -> Any:
        return await self._call("GET", path, params=params)

    async def _post(self, path: str, body: Any = None) -> Any:
        return await self._call("POST", path, body=body if body is not None else {})

    async def _sse(self, path: str, **params: Any) -> Any:
        async with self._client().get(self.url + path, params={key: value for key, value in params.items() if value is not None}, timeout=aiohttp.ClientTimeout(total=None)) as response:
            if response.status >= 400:
                raise error_of(response.status, await response.json(content_type=None))
            async for raw in response.content:
                line = raw.decode("utf-8").rstrip("\r\n")
                if not line.startswith("data: "):
                    continue
                data = json.loads(line[6:])
                if data.get("type") == "eof":
                    return
                yield data

    # --- те же методы, что у CoreApi: порядок и сигнатуры совпадают (проверяет tests/test_service.py) ------------------
    async def status(self, *, wait: bool = False) -> dict[str, Any]:
        """Снимок состояния — как у локального контракта: сразу, с «проверяется» на месте не успевших проверок.
        Клиент командной строки просит ``wait=True``: ему нужен настоящий ответ, а не «проверяется» (FR-UI-014)."""
        return await self._get("/api/status", wait="1" if wait else None)

    async def dashboard(self, *, days: int = 7, project_id: str | None = None) -> dict[str, Any]:
        return await self._get("/api/dashboard", days=days, project_id=project_id)

    async def create_session(self, *, cwd: str = "", title: str = "", interface: str = "cli", mode: str = "default", task_id: str | None = None) -> dict[str, Any]:
        return await self._post("/api/sessions", {"cwd": cwd, "title": title, "interface": interface, "mode": mode, "task_id": task_id})

    async def list_sessions(self, *, status: str | None = "active", limit: int = 50, project_id: str | None = None) -> list[dict[str, Any]]:
        return await self._get("/api/sessions", status=status, limit=limit, project_id=project_id)

    async def get_session(self, session_id: str) -> dict[str, Any]:
        return await self._get(f"/api/sessions/{session_id}")

    async def set_mode(self, session_id: str, mode: str, *, interface: str | None = None) -> dict[str, Any]:
        return await self._post(f"/api/sessions/{session_id}/mode", {"mode": mode, "interface": interface})

    async def close_session(self, session_id: str) -> dict[str, Any]:
        return await self._post(f"/api/sessions/{session_id}/close")

    async def history(self, session_id: str, *, after: int = 0, types: tuple[str, ...] | None = None, limit: int | None = None, raw: bool = False) -> list[dict[str, Any]]:
        return await self._get(f"/api/sessions/{session_id}/history", after=after, types=list(types) if types else None, limit=limit, raw="1" if raw else None)

    async def submit_message(self, session_id: str, text: str, *, interface: str = "cli", task_id: str | None = None, resume_run_id: str | None = None, profile: str | None = None, alias: str | None = None, attachments: list[str] | None = None, meta: dict[str, Any] | None = None, queue: bool = False) -> dict[str, Any]:
        return await self._post(f"/api/sessions/{session_id}/messages", {"text": text, "interface": interface, "task_id": task_id, "resume_run_id": resume_run_id, "profile": profile, "alias": alias, "attachments": attachments, "meta": meta, "queue": queue})

    async def queued(self, session_id: str) -> list[dict[str, Any]]:
        return await self._get(f"/api/sessions/{session_id}/queue")

    async def active_run(self, session_id: str) -> dict[str, Any]:
        return await self._get(f"/api/sessions/{session_id}/runs/active")

    async def export(self, session_id: str = "", *, task_id: str = "") -> dict[str, Any]:
        return await self._get(f"/api/sessions/{session_id}/export" if session_id else f"/api/tasks/{task_id}/export")

    async def queue_status(self, session_id: str, queue_id: str) -> dict[str, Any]:
        return await self._get(f"/api/sessions/{session_id}/queue/{queue_id}")

    async def wait_run(self, run_id: str, *, timeout_s: float | None = None) -> dict[str, Any]:
        return await self._call("POST", f"/api/runs/{run_id}/wait", body={"timeout_s": timeout_s}, timeout_s=(timeout_s + 30.0) if timeout_s else LONG_S)

    async def stream(self, session_id: str | None = None, *, after: int = 0, run_id: str | None = None, keepalive_s: float = 15.0) -> Any:
        async for event in self._sse(f"/api/sessions/{session_id}/events" if session_id else "/api/events", after=after, run_id=run_id):
            yield event

    async def steer(self, run_id: str, text: str, *, interface: str = "cli") -> dict[str, Any]:
        return await self._post(f"/api/runs/{run_id}/steer", {"text": text, "interface": interface})

    async def cancel_run(self, run_id: str, *, interface: str = "cli") -> dict[str, Any]:
        return await self._post(f"/api/runs/{run_id}/cancel", {"interface": interface})

    async def pending(self, session_id: str | None = None) -> list[dict[str, Any]]:
        return await self._get("/api/pending", session_id=session_id)

    async def wait_pending(self, session_id: str | None = None, *, timeout_s: float = 30.0) -> dict[str, Any]:
        return await self._get("/api/interactions/wait", session_id=session_id, timeout_s=timeout_s)

    async def answer(self, interaction_id: str, answer: dict[str, Any], *, interface: str = "cli") -> dict[str, Any]:
        return await self._post(f"/api/interactions/{interaction_id}/answer", {"answer": answer, "interface": interface})

    async def approve(self, interaction_id: str, decision: str, *, comment: str = "", interface: str = "cli") -> dict[str, Any]:
        return await self._post(f"/api/interactions/{interaction_id}/approve", {"decision": decision, "comment": comment, "interface": interface})

    async def interactions(self, session_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        return await self._get(f"/api/sessions/{session_id}/interactions", limit=limit)

    async def create_task(self, goal: str, *, title: str = "", kind: str = "free_request", session_id: str = "", project_id: str | None = None, description: str = "", priority: str | None = None, hidden: bool = False, assignee: str = "", parent: str = "", role: str = "") -> dict[str, Any]:
        return await self._post("/api/tasks", {"goal": goal, "title": title, "kind": kind, "session_id": session_id, "project_id": project_id, "description": description, "priority": priority, "hidden": hidden, "assignee": assignee, "parent": parent, "role": role})

    async def update_task(self, task_id: str, **fields: Any) -> dict[str, Any]:
        return await self._post(f"/api/tasks/{task_id}/update", fields)

    async def list_tasks(self, *, status: str | None = None, project_id: str | None = None, kind: str | None = None, limit: int = 100, hidden: bool = False, assignee: str | None = None) -> list[dict[str, Any]]:
        return await self._get("/api/tasks", status=status, project_id=project_id, kind=kind, limit=limit, hidden="1" if hidden else None, assignee=assignee)

    async def get_task(self, task_id: str) -> dict[str, Any]:
        return await self._get(f"/api/tasks/{task_id}")

    async def transition_task(self, task_id: str, target: str, *, reason: str = "", session_id: str = "") -> dict[str, Any]:
        return await self._post(f"/api/tasks/{task_id}/transition", {"target": target, "reason": reason, "session_id": session_id})

    async def comment_task(self, task_id: str, body: str) -> dict[str, Any]:
        return await self._post(f"/api/tasks/{task_id}/comments", {"body": body})

    async def board(self, project_id: str | None = None) -> dict[str, list[dict[str, Any]]]:
        return await self._get("/api/board", project_id=project_id)

    async def turns(self, session_id: str) -> list[dict[str, Any]]:
        return await self._get(f"/api/sessions/{session_id}/turns")

    async def rewind(self, session_id: str, turns: int = 1) -> dict[str, Any]:
        return await self._post(f"/api/sessions/{session_id}/rewind", {"turns": turns})

    async def retry(self, session_id: str, *, interface: str = "cli") -> dict[str, Any]:
        return await self._post(f"/api/sessions/{session_id}/retry", {"interface": interface})

    async def branch(self, session_id: str, turns: int = 0, *, title: str = "") -> dict[str, Any]:
        return await self._post(f"/api/sessions/{session_id}/branch", {"turns": turns, "title": title})

    async def restore(self, session_id: str, snapshot_id: str) -> dict[str, Any]:
        return await self._post(f"/api/sessions/{session_id}/restore", {"snapshot_id": snapshot_id})

    async def why(self, session_id: str, *, run_id: str | None = None) -> dict[str, Any]:
        return await self._get(f"/api/sessions/{session_id}/why", run_id=run_id)

    async def rules(self, session_id: str, *, tool: str | None = None) -> list[dict[str, Any]]:
        return await self._get(f"/api/sessions/{session_id}/rules", tool=tool)

    async def notifications(self, *, unread: bool | None = None, kind: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        return await self._get("/api/notifications", unread="1" if unread else None, kind=kind, limit=limit)

    async def mark_read(self, ids: list[str] | None = None) -> dict[str, Any]:
        return await self._post("/api/notifications/read", {"ids": ids})

    async def notify(self, kind: str, text: str, *, session_id: str | None = None) -> dict[str, Any]:
        return await self._post("/api/notifications", {"kind": kind, "text": text, "session_id": session_id})

    async def frameworks(self, session_id: str | None = None) -> list[dict[str, Any]]:
        return await self._get("/api/frameworks", session_id=session_id)

    async def install_framework(self, framework_id: str, *, scope: str, scope_ref: str = "", params: dict[str, Any] | None = None) -> dict[str, Any]:
        return await self._post(f"/api/frameworks/{framework_id}/install", {"scope": scope, "scope_ref": scope_ref, "params": params})

    async def uninstall_framework(self, installation_id: str) -> dict[str, Any]:
        return await self._post(f"/api/installations/{installation_id}/delete")

    async def activate_framework(self, framework_id: str) -> dict[str, Any]:
        return await self._post(f"/api/frameworks/{framework_id}/activate")

    async def trust_project(self, root: str, trusted: bool) -> dict[str, Any]:
        return await self._post("/api/projects/trust", {"root": root, "trusted": trusted})

    async def jobs(self, *, kind: str | None = None, only_enabled: bool = False) -> list[dict[str, Any]]:
        return await self._get("/api/jobs", kind=kind, only_enabled="1" if only_enabled else None)

    async def run_job(self, job_id: str) -> dict[str, Any]:
        return await self._post(f"/api/jobs/{job_id}/run")

    async def set_job_enabled(self, job_id: str, enabled: bool) -> dict[str, Any]:
        return await self._post(f"/api/jobs/{job_id}/enabled", {"enabled": enabled})

    async def audit(self, *, action: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        return await self._get("/api/audit", action=action, limit=limit)

    async def traces(self, *, trace_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        return await self._get("/api/traces", trace_id=trace_id, limit=limit)

    async def trace_view(self, trace_id: str) -> dict[str, Any]:
        return await self._get("/api/traces/view", trace_id=trace_id)

    async def projects(self) -> list[dict[str, Any]]:
        return await self._get("/api/projects")

    async def secrets(self) -> list[str]:
        return await self._get("/api/secrets")

    async def automaton_table(self) -> list[dict[str, Any]]:
        return await self._get("/api/automaton")

    async def manifest(self) -> list[dict[str, Any]]:
        return await self._get("/api/admin/manifest")

    async def admin(self, domain: str, operation: str, args: dict[str, Any] | None = None) -> Any:
        return await self._post(f"/api/admin/{domain}/{operation}", args or {})

    async def shutdown(self) -> dict[str, Any]:
        return await self._post("/api/shutdown")


__all__ = ["RemoteCore", "error_of"]
