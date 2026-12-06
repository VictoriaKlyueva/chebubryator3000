"""Мок-шлюз для тестов и демонстрации: OpenAI-совместимый сервер с сценариями ответов (NFR-009).

Поддерживает ``/v1/chat/completions`` (стриминг SSE, ``tool_calls``, ``usage``), ``/v1/embeddings`` и
``/health/liveliness``. Ответы ставятся в очередь сценарием теста; запросы записываются для проверок.
Эмбеддинги детерминированные: мешок хэшированных n-грамм — общие слова дают более высокий косинус.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import time
from typing import Any

from chebubryator3000.core.telemetry import get_logger

log = get_logger("gateway.mock")


def text(content: str, *, reasoning: str = "", finish: str | None = None) -> dict[str, Any]:
    """Сценарий: текстовый ответ."""
    return {"kind": "text", "content": content, "reasoning": reasoning, "finish": finish}


def tool_calls(*calls: tuple[str, dict[str, Any]], content: str = "") -> dict[str, Any]:
    """Сценарий: ответ с вызовами инструментов ``tool_calls(("fs_read", {"path": "a.txt"}), …)``."""
    return {"kind": "tool_calls", "calls": [{"name": n, "arguments": a} for n, a in calls], "content": content}


def handler(fn: Any) -> dict[str, Any]:
    """Сценарий: функция ``async def (body) -> сценарий``."""
    return {"kind": "handler", "fn": fn}


def usage(tokens_in: int, tokens_out: int, *, cache_read: int = 0, reasoning: int = 0) -> dict[str, Any]:
    """Явный расход ответа; иначе — по длине запроса и ответа."""
    return {"prompt_tokens": tokens_in, "completion_tokens": tokens_out, "prompt_tokens_details": {"cached_tokens": cache_read}, "completion_tokens_details": {"reasoning_tokens": reasoning}}


class MockGateway:
    def __init__(self, *, host: str = "127.0.0.1", port: int = 0, embed_dim: int = 32, model: str = "mock-1") -> None:
        self.host = host
        self.port = port
        self.embed_dim = embed_dim
        self.model = model
        self.queue: list[dict[str, Any]] = []
        self.fallback: dict[str, Any] | None = None  # сценарий по умолчанию, пока очередь пуста (обычно — handler по содержимому запроса)
        self.requests: list[dict[str, Any]] = []
        self.headers: list[dict[str, str]] = []
        self.fail_with: list[tuple[int, str | dict[str, Any]]] = []
        self.latency_s = 0.0
        self.chunk_size = 12
        self._server: Any = None
        self.url = ""
        self.on_request: Any = None

    # --- сценарии ----------------------------------------------------------------------------------------------
    def enqueue(self, *replies: dict[str, Any]) -> None:
        self.queue.extend(replies)

    def next(self, body: dict[str, Any]) -> dict[str, Any]:
        if self.queue:
            return self.queue.pop(0)
        if self.fallback is not None:
            return self.fallback
        messages = body.get("messages") or []
        last = messages[-1] if messages else {}
        content = last.get("content") if isinstance(last, dict) else ""
        summary = content if isinstance(content, str) else json.dumps(content)[:200]
        return text(f"Эхо мок-шлюза: {summary[:80]}")

    # --- жизненный цикл ----------------------------------------------------------------------------------------
    async def start(self) -> str:
        from aiohttp import web

        app = web.Application()
        app.router.add_post("/v1/chat/completions", self._chat)
        app.router.add_post("/v1/embeddings", self._embeddings)
        app.router.add_get("/health/liveliness", self._health)
        app.router.add_get("/health", self._health)
        app.router.add_get("/v1/models", self._models)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, self.host, self.port)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]  # type: ignore[attr-defined]
        self._server = runner
        self.url = f"http://{self.host}:{self.port}"
        return self.url

    async def stop(self) -> None:
        if self._server is not None:
            await self._server.cleanup()
            self._server = None

    # --- обработчики -------------------------------------------------------------------------------------------
    async def _health(self, request: Any) -> Any:
        from aiohttp import web

        return web.json_response({"status": "healthy"})

    async def _models(self, request: Any) -> Any:
        from aiohttp import web

        names = [self.model] + [name for name in ("fast", "standard", "strong", "reasoner", "embed") if name != self.model]  # как настоящий провайдер: своя модель — первой
        return web.json_response({"data": [{"id": name} for name in names]})

    async def _record(self, request: Any) -> dict[str, Any]:
        body = await request.json()
        self.requests.append(body)
        self.headers.append({k: v for k, v in request.headers.items() if k.startswith("x-chebubryator3000") or k == "traceparent"})
        if self.on_request is not None:
            self.on_request(body)
        if self.latency_s:
            await asyncio.sleep(self.latency_s)
        return body

    async def _fail_if_asked(self) -> Any:
        if self.fail_with:
            from aiohttp import web

            status, payload = self.fail_with.pop(0)
            return web.json_response(payload if isinstance(payload, dict) else {"error": {"message": payload}}, status=status)
        return None

    async def _chat(self, request: Any) -> Any:
        from aiohttp import web

        body = await self._record(request)
        failed = await self._fail_if_asked()
        if failed is not None:
            return failed
        scenario = self.next(body)
        if scenario["kind"] == "handler":
            scenario = await scenario["fn"](body)
            if isinstance(scenario, web.Response):
                return scenario
        plain = self._plain(scenario, body)
        if body.get("stream"):
            response = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
            await response.prepare(request)
            message = plain["choices"][0]["message"]
            content = message.get("content") or ""
            for start in range(0, len(content), self.chunk_size):
                await self._send(response, {"model": self.model, "choices": [{"index": 0, "delta": {"content": content[start : start + self.chunk_size]}}]})
            for position, call in enumerate(message.get("tool_calls") or []):
                pieces = _split(call["function"]["arguments"], 2)
                await self._send(
                    response,
                    {
                        "model": self.model,
                        "choices": [{"index": 0, "delta": {"tool_calls": [{"index": position, "id": call["id"], "type": "function", "function": {"name": call["function"]["name"], "arguments": pieces[0]}}]}}],
                    },
                )
                for piece in pieces[1:]:
                    await self._send(
                        response,
                        {"model": self.model, "choices": [{"index": 0, "delta": {"tool_calls": [{"index": position, "function": {"arguments": piece}}]}}]},
                    )
            await self._send(response, {"model": self.model, "choices": [{"index": 0, "delta": {}, "finish_reason": plain["choices"][0]["finish_reason"]}]})
            await self._send(response, {"model": self.model, "choices": [], "usage": plain["usage"]})
            await response.write(b"data: [DONE]\n\n")
            await response.write_eof()
            return response
        return web.json_response(plain)

    @staticmethod
    async def _send(response: Any, chunk: dict[str, Any]) -> None:
        await response.write(b"data: " + json.dumps(chunk, ensure_ascii=False).encode("utf-8") + b"\n\n")

    async def _embeddings(self, request: Any) -> Any:
        from aiohttp import web

        body = await self._record(request)
        failed = await self._fail_if_asked()
        if failed is not None:
            return failed
        texts = body.get("input") or []
        if isinstance(texts, str):
            texts = [texts]
        data = [{"index": i, "embedding": self.vector(t)} for i, t in enumerate(texts)]
        return web.json_response({"data": data, "model": body.get("model", "embed"), "usage": usage(sum(len(t) for t in texts) // 4, 0)})

    def vector(self, text: str) -> list[float]:
        vec = [0.0] * self.embed_dim
        for token in _tokens(text):
            index = int(hashlib.md5(token.encode("utf-8")).hexdigest(), 16) % self.embed_dim
            vec[index] += 1.0
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]

    # --- формирование ответа ----------------------------------------------------------------------------------
    def _plain(self, scenario: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        if scenario["kind"] == "text":
            message: dict[str, Any] = {"role": "assistant", "content": scenario["content"]}
            if scenario.get("reasoning"):
                message["reasoning_content"] = scenario["reasoning"]
            finish = scenario.get("finish") or "stop"
        else:
            message = {
                "role": "assistant",
                "content": scenario.get("content") or None,
                "tool_calls": [
                    {
                        "id": f"call_{i}_{int(time.time() * 1000) % 100000}",
                        "type": "function",
                        "function": {"name": c["name"], "arguments": json.dumps(c["arguments"], ensure_ascii=False)},
                    }
                    for i, c in enumerate(scenario["calls"])
                ],
            }
            finish = "tool_calls"
        prompt_tokens = max(1, len(json.dumps(body.get("messages"), ensure_ascii=False)) // 4)
        totals = usage(prompt_tokens, len(json.dumps(message, ensure_ascii=False)) // 4)
        totals.update(scenario.get("usage") or {})  # явный расход сценария — для тестов бюджетов
        return {
            "id": "chatcmpl-mock",
            "object": "chat.completion",
            "model": self.model,
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": totals,
        }


def _split(text: str, parts: int) -> list[str]:
    if not text:
        return [""]
    size = max(1, math.ceil(len(text) / parts))
    return [text[i : i + size] for i in range(0, len(text), size)]


def _tokens(text: str) -> list[str]:
    words = re.findall(r"[a-zа-яё0-9]+", text.lower())
    grams = list(words)
    for word in words:
        if len(word) > 3:
            grams.extend(word[i : i + 3] for i in range(len(word) - 2))
    return grams
