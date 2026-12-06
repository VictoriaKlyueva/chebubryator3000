"""Идентификаторы сущностей и трасс.

У каждого идентификатора есть префикс вида сущности — так его видно в журнале, трассе, логе шлюза (принцип 7 анализа).
"""

from __future__ import annotations

import secrets
import uuid

PREFIXES: dict[str, str] = {
    "task": "tsk",
    "session": "ses",
    "run": "run",
    "interaction": "int",
    "project": "prj",
    "principal": "pr",
    "framework": "fw",
    "installation": "ins",
    "changeset": "chg",
    "gate": "gate",
    "outbox": "out",
    "memory": "mem",
    "snapshot": "snap",
    "job": "job",
    "notification": "ntf",
    "eval": "evl",
    "profile": "prof",
    "role": "role",
    "binding": "rb",
    "comment": "cmt",
    "criterion": "ac",
    "procedure_run": "prun",
    "step": "stp",
    "candidate": "cand",
    "blueprint": "bp",
    "plugin": "plg",
    "spec": "spec",
    "requirement": "req",
    "scenario": "scn",
    "delta": "dlt",
    "changeset_item": "csi",
    "usage": "usg",
    "decision": "dec",
    "grant": "grt",
    "rule": "rule",
    "mcp": "mcp",
    "exec": "exec",
    "handoff": "ho",
}


def new_id(kind: str) -> str:
    """Новый идентификатор вида сущности: ``new_id("task") -> "tsk_<hex>"``."""
    prefix = PREFIXES.get(kind, kind)
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


def new_trace_id() -> str:
    """Идентификатор трассы: 32 hex-символа (совместимо с W3C trace-id)."""
    return secrets.token_hex(16)


def new_span_id() -> str:
    """Идентификатор спана: 16 hex-символов."""
    return secrets.token_hex(8)


def id_kind(value: str) -> str | None:
    """Вид сущности по префиксу идентификатора (или ``None``)."""
    prefix = value.split("_", 1)[0] if "_" in value else ""
    for kind, p in PREFIXES.items():
        if p == prefix:
            return kind
    return None


def short(value: str | None, keep: int = 12) -> str:
    """Короткая форма идентификатора для интерфейса."""
    if not value:
        return "—"
    return value if len(value) <= keep else value[:keep] + "…"
