"""Подставной MCP-сервер для тестов: JSON-RPC 2.0 по строкам stdin/stdout (транспорт stdio).

Запускается ядром как дочерний процесс. Инструменты с разными аннотациями (чтение, необратимое, без аннотаций),
ошибающийся и медленный инструменты, ресурс, промпт, уведомление «список изменился».
"""

from __future__ import annotations

import json
import os
import sys
import time

TOOLS = [
    {"name": "echo", "description": "Повторить текст", "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}, "annotations": {"readOnlyHint": True}},
    {"name": "drop", "description": "Удалить всё", "inputSchema": {"type": "object", "properties": {}}, "annotations": {"destructiveHint": True}},
    {"name": "unknown", "description": "Без аннотаций", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "fail", "description": "Всегда ошибка", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "slow", "description": "Долго думает", "inputSchema": {"type": "object", "properties": {"seconds": {"type": "number"}}}},
    {"name": "has_token", "description": "Задан ли тестовый секрет в окружении", "inputSchema": {"type": "object", "properties": {}}},
]


def handle(message: dict) -> dict | None:
    method = message.get("method")
    params = message.get("params") or {}
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion"), "capabilities": {"tools": {"listChanged": True}, "resources": {}, "prompts": {}}, "serverInfo": {"name": "test-stdio", "version": "1.0.0"}}
    if method == "notifications/initialized":
        return None
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "resources/list":
        return {"resources": [{"uri": "file:///notes", "name": "notes", "mimeType": "text/plain"}]}
    if method == "prompts/list":
        return {"prompts": [{"name": "greet", "arguments": [{"name": "who"}]}]}
    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if name == "echo":
            return {"content": [{"type": "text", "text": "эхо: " + str(arguments.get("text") or "")}]}
        if name == "drop":
            return {"content": [{"type": "text", "text": "удалено (тест)"}]}
        if name == "unknown":
            return {"content": [{"type": "text", "text": "без аннотаций"}], "structuredContent": {"ok": True}}
        if name == "fail":
            return {"content": [{"type": "text", "text": "отказ сервера"}], "isError": True}
        if name == "slow":
            time.sleep(float(arguments.get("seconds") or 5))
            return {"content": [{"type": "text", "text": "наконец-то"}]}
        if name == "has_token":
            return {"content": [{"type": "text", "text": "да" if os.environ.get("TEST_TOKEN") else "нет"}]}
    if method == "resources/read":
        return {"contents": [{"uri": params.get("uri"), "mimeType": "text/plain", "text": "заметка из ресурса"}]}
    if method == "prompts/get":
        who = (params.get("arguments") or {}).get("who") or "незнакомец"
        return {"messages": [{"role": "user", "content": {"type": "text", "text": f"Привет, {who}"}}]}
    return {"error": {"code": -32601, "message": f"Неизвестный метод {method}"}}


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        if message.get("method") == "tools/call" and (message.get("params") or {}).get("name") == "unknown":
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}, ensure_ascii=False) + "\n")
            sys.stdout.flush()
        reply = handle(message)
        if reply is None or "id" not in message:
            continue
        if "error" in reply:
            response = {"jsonrpc": "2.0", "id": message["id"], "error": reply["error"]}
        else:
            response = {"jsonrpc": "2.0", "id": message["id"], "result": reply}
        sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
