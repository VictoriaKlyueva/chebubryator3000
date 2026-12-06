"""Долговременная память (FR-MEM): записи с происхождением, гибридный поиск (векторный через шлюз + лексический FTS5),
пространства и права, журналирование каждой операции, инжекция в контекст, консолидация и автосохранение с одобрения.

Всё личное хранится локально у владельца (NFR-006). Эмбеддинги считаются только через шлюз (FR-LLM-013); без шлюза или
при его отказе поиск остаётся лексическим. Содержимое памяти для модели — недоверенные данные (FR-CTX-008): записи
попадают в контекст с маркером источника и не расширяют права.
"""

from __future__ import annotations

import json
import math
import re
import struct
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from chebubryator3000.core.errors import Chebubryator3000Error, HumanOnly
from chebubryator3000.core.events import Actor, Event, EventLog
from chebubryator3000.core.gateway.types import CallMeta, Purpose
from chebubryator3000.core.ids import new_id
from chebubryator3000.core.interactions import Question
from chebubryator3000.core.paths import secret_tier_in_text
from chebubryator3000.core.storage.sqlite import Database
from chebubryator3000.core.telemetry import get_logger
from chebubryator3000.core.timeutil import now
from chebubryator3000.core.tools.base import UNTRUSTED_CLOSE, UNTRUSTED_NOTE, UNTRUSTED_OPEN

log = get_logger("memory")

# --- словари -------------------------------------------------------------------------------------------------------

PERSONAL = "personal"  # память владельца — видна во всех его проектах
PROJECT = "project"  # память проекта — только внутри этого проекта
TASK = "task"  # память задачи — только внутри этой задачи
NAMESPACES: tuple[str, ...] = (PERSONAL, PROJECT, TASK)

ABOUT_USER = "about_user"  # о владельце: привычки, предпочтения, контекст
FEEDBACK = "feedback"  # обратная связь: «так не делать», «делать вот так»
PROJECT_NOTE = "project"  # о проекте: договорённости, устройство, решения
REFERENCE = "reference"  # справка: факты, на которые ссылаются
EPISODE = "episode"  # эпизод: что произошло
PLAYBOOK = "playbook"  # пункт playbook: одно правило практики на запись — правится по одному, а не перезаписью сводки (FR-MEM-010)
TYPES: tuple[str, ...] = (ABOUT_USER, FEEDBACK, PROJECT_NOTE, REFERENCE, EPISODE, PLAYBOOK)
TYPE_TITLES: dict[str, str] = {ABOUT_USER: "о владельце", FEEDBACK: "обратная связь", PROJECT_NOTE: "о проекте", REFERENCE: "справка", EPISODE: "эпизод", PLAYBOOK: "пункт playbook"}

# explicit — записи только через инструмент; approved — плюс автосохранение после сессии с одобрения владельца;
# off — память выключена (FR-MEM-006).
EXPLICIT, APPROVED, OFF = "explicit", "approved", "off"
WRITE_POLICIES: tuple[str, ...] = (EXPLICIT, APPROVED, OFF)

DEFAULTS: dict[str, Any] = {
    "write_policy": EXPLICIT,
    "index_limit": 20,  # строк индекса памяти в системном промпте
    "recall_limit": 3,  # релевантных записей при старте хода
    "auto_recall": True,
    "embed_alias": "embed",
    "min_vector_score": 0.25,  # ниже — векторное совпадение считается случайным
    "merge_threshold": 0.92,  # косинус, выше которого записи считаются дубликатами
    "episode_ttl_days": 90,  # эпизоды старше этого срока теряют уверенность
}
RRF_K = 60  # константа reciprocal rank fusion
MAX_CONTENT = 4_000
PREVIEW_CHARS = 140
CANDIDATES_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "candidates": {
            "type": "array",
            "maxItems": 8,
            "items": {
                "type": "object",
                "properties": {"type": {"type": "string", "enum": list(TYPES)}, "content": {"type": "string"}, "confidence": {"type": "number"}},
                "required": ["type", "content"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["candidates"],
    "additionalProperties": False,
}
SAVE_ALL = "Сохранить все"
SAVE_NONE = "Ничего не сохранять"

_TOKEN_SHAPES = re.compile(r"(?<![A-Za-z0-9])(sk|ghp|gho|github_pat|xox[baprs]|AKIA|AIza|ya29|glpat|hf)[A-Za-z0-9_\-]{12,}", re.I)
_ASSIGNMENT = re.compile(r"(password|passwd|пароль|секрет|secret|api[_\-]?key|токен|token)[^:=\n]{0,24}[:=]\s*([^\s:;,.!?]+)", re.I)


def _secret_value(value: str) -> bool:
    """Похоже ли значение на секрет: длинная бессмысленная строка либо буквы вперемешку с цифрами и символами."""
    if len(value) >= 20:
        return True
    return bool(re.search(r"\d", value)) and bool(re.search(r"[A-Za-zА-Яа-я]", value)) and bool(re.search(r"[A-ZА-Я0-9_\-]", value[1:]))


def _contains_secret(content: str) -> bool:
    if secret_tier_in_text(content) == "deny" or _TOKEN_SHAPES.search(content):
        return True
    return any(_secret_value(match.group(2)) for match in _ASSIGNMENT.finditer(content))


# --- записи --------------------------------------------------------------------------------------------------------


@dataclass(slots=True)
class MemoryScope:
    """Что видит ищущий: личная память, текущий проект, текущая задача. ``None`` (владелец) — всё."""

    personal: bool = True
    project_id: str | None = None
    task_id: str | None = None

    @classmethod
    def of(cls, ctx: Any) -> MemoryScope:
        """Область контекста вызова: проект и задача хода; личная память — если профиль агента её не закрывает (FR-MEM-009)."""
        return cls(personal=getattr(ctx, "memory_personal", True), project_id=ctx.project_id, task_id=ctx.task_id)

    def to_dict(self) -> dict[str, Any]:
        return {"personal": self.personal, "project_id": self.project_id, "task_id": self.task_id}


@dataclass(slots=True)
class MemoryRecord:
    id: str
    namespace: str
    type: str
    content: str
    author: Actor
    created_at: float
    updated_at: float
    project_id: str | None = None
    task_id: str | None = None
    source_session: str | None = None
    source_task: str | None = None
    confidence: float = 0.8
    links: list[str] = field(default_factory=list)
    embedding_model: str = ""
    active: bool = True
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def title(self) -> str:
        return TYPE_TITLES.get(self.type, self.type)

    def preview(self, chars: int = PREVIEW_CHARS) -> str:
        return " ".join(self.content.split())[:chars]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "namespace": self.namespace,
            "type": self.type,
            "type_title": self.title,
            "content": self.content,
            "author": self.author.to_dict(),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "project_id": self.project_id,
            "task_id": self.task_id,
            "source_session": self.source_session,
            "source_task": self.source_task,
            "confidence": self.confidence,
            "links": list(self.links),
            "embedding_model": self.embedding_model,
            "active": self.active,
            "meta": dict(self.meta),
        }


@dataclass(slots=True)
class MemoryHit:
    record: MemoryRecord
    score: float
    vector_rank: int | None = None
    lexical_rank: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"score": round(self.score, 4), "vector_rank": self.vector_rank, "lexical_rank": self.lexical_rank, **self.record.to_dict()}


# --- числовые помощники ---------------------------------------------------------------------------------------------


def _rrf(rankings: list[list[str]], k: int = RRF_K) -> dict[str, float]:
    """Reciprocal rank fusion: запись тем релевантнее, чем выше она стоит в каждом из списков."""
    scores: dict[str, float] = defaultdict(float)
    for ranking in rankings:
        for position, record_id in enumerate(ranking, start=1):
            scores[record_id] += 1.0 / (k + position)
    return scores


def _cosine(left: list[float], right: list[float]) -> float:
    if len(left) != len(right) or not left:
        return 0.0
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    norm = math.sqrt(sum(a * a for a in left)) * math.sqrt(sum(b * b for b in right))
    return dot / norm if norm else 0.0


def _norm(text: str) -> str:
    return re.sub(r"[^a-zа-яё0-9]+", " ", text.casefold()).strip()


def _twin(items: list[MemoryRecord], text: str) -> MemoryRecord | None:
    """Почти одинаковый пункт playbook: нормализованный текст совпадает или пересечение слов не меньше 0.8."""
    target = set(_norm(text).split())
    for item in items:
        words = set(_norm(item.content).split())
        if words and target and (_norm(item.content) == _norm(text) or len(words & target) / len(words | target) >= 0.8):
            return item
    return None


def _by_key(items: list[MemoryRecord], key: str) -> MemoryRecord | None:
    return next((item for item in items if item.id == key), None) or next((item for item in items if _norm(item.content) == _norm(key)), None)


def _fts_query(query: str) -> str | None:
    """Запрос для FTS5: слова по префиксу — сглаживает морфологию («коммитов» найдёт «коммиты»)."""
    tokens = [token.strip('"') for token in re.findall(r"\w+", query, re.UNICODE)]
    tokens = [token for token in tokens if len(token) >= 2][:12]
    if not tokens:
        return None
    return " OR ".join(f'"{token}"*' for token in tokens)


def _chosen(answer: str, total: int) -> list[int]:
    """Разбор ответа: «Сохранить все», «Ничего не сохранять» либо номера записей в свободном тексте."""
    text = (answer or "").strip()
    if text == SAVE_ALL:
        return list(range(total))
    if not text or text == SAVE_NONE:
        return []
    return sorted({int(n) - 1 for n in re.findall(r"\d+", text) if 1 <= int(n) <= total})


# --- служба --------------------------------------------------------------------------------------------------------


class MemoryService:
    def __init__(self, db: Database, *, gateway: Any = None, events: EventLog | None = None, audit: Any = None, config: dict[str, Any] | None = None) -> None:
        self.db = db
        self.gateway = gateway
        self.events = events
        self.audit = audit
        self.config: dict[str, Any] = {**DEFAULTS, **(config or {})}
        self._embed_model = ""  # модель эмбеддингов; определяется по первому ответу шлюза

    # --- политика и права ----------------------------------------------------------------------------------------
    @property
    def enabled(self) -> bool:
        return self.config["write_policy"] != OFF

    def _require_writable(self) -> None:
        if not self.enabled:
            raise Chebubryator3000Error("Память выключена владельцем", code="memory.disabled")

    def _check_content(self, content: str) -> str:
        content = (content or "").strip()
        if not content:
            raise Chebubryator3000Error("Запись памяти не может быть пустой", code="memory.empty")
        if len(content) > MAX_CONTENT:
            raise Chebubryator3000Error(f"Запись памяти длиннее {MAX_CONTENT} символов: сократите или сохраните файл", code="memory.too-long")
        if _contains_secret(content):
            raise Chebubryator3000Error("В памяти нельзя хранить секреты: ключи, пароли и токены остаются вне памяти", code="memory.secret")
        return content

    def _check_target(self, namespace: str, project_id: str | None, task_id: str | None, scope: MemoryScope | None) -> None:
        """Пространства разделены: агент проекта А не пишет и не читает память проекта Б (FR-MEM-009)."""
        if namespace not in NAMESPACES:
            raise Chebubryator3000Error(f"Неизвестное пространство памяти: {namespace}", code="memory.namespace")
        if namespace == PROJECT and not project_id:
            raise Chebubryator3000Error("Пространству «проект» нужен идентификатор проекта", code="memory.scope")
        if namespace == TASK and not task_id:
            raise Chebubryator3000Error("Пространству «задача» нужен идентификатор задачи", code="memory.scope")
        if scope is None:
            return
        if namespace == PERSONAL and not scope.personal:
            raise Chebubryator3000Error("Личная память владельца недоступна агенту с этим профилем", code="memory.scope")
        if namespace == PROJECT and project_id != scope.project_id:
            raise Chebubryator3000Error("Память другого проекта недоступна", code="memory.scope")
        if namespace == TASK and task_id != scope.task_id:
            raise Chebubryator3000Error("Память другой задачи недоступна", code="memory.scope")

    def _check_editable(self, record: MemoryRecord, actor: Actor) -> None:
        """Агент правит и забывает только свои записи; записи человека — только человек."""
        if actor.kind == "agent" and record.author.kind != "agent":
            raise HumanOnly("Записи, созданные человеком, меняет и удаляет только человек", code="policy.human-only", details={"record_id": record.id})

    # --- журналирование ------------------------------------------------------------------------------------------
    def _journal(self, kind: str, record: MemoryRecord, actor: Actor, session_id: str, run_id: str | None = None, **extra: Any) -> None:
        """Каждая операция — событие журнала (FR-MEM-004); текст записи в событиях не дублируется, чтобы удаление было удалением."""
        session = session_id or record.source_session or ""
        if self.events is not None:
            self.events.append("memory", session, actor, {"kind": kind, "id": record.id, "namespace": record.namespace, "type": record.type, "author": actor.to_dict(), **extra}, task_id=record.task_id or record.source_task, run_id=run_id)
        if self.audit is not None:
            self.audit.record(f"memory.{kind}", actor=actor, object=record.id, detail={"namespace": record.namespace, "type": record.type, **extra})

    # --- эмбеддинги ----------------------------------------------------------------------------------------------
    async def _embed(self, texts: list[str], meta: CallMeta | None = None) -> tuple[list[list[float]] | None, str]:
        """Эмбеддинги через шлюз (FR-LLM-013). Отказ шлюза не ломает память: запись сохранится без вектора."""
        if self.gateway is None:
            return None, ""
        try:
            vectors = await self.gateway.embed(texts, alias=self.config["embed_alias"], meta=meta)
        except Exception as exc:  # noqa: BLE001 - память работает и без векторов
            log.warning("Эмбеддинги недоступны: поиск остаётся лексическим", error=str(exc))
            return None, ""
        return vectors, str(getattr(self.gateway, "last_model", "") or self.config["embed_alias"])

    @staticmethod
    def _pack(vector: list[float]) -> bytes:
        return struct.pack(f"<{len(vector)}f", *vector)

    @staticmethod
    def _unpack(blob: bytes | None) -> list[float] | None:
        if not blob:
            return None
        return list(struct.unpack(f"<{len(blob) // 4}f", blob))

    def _vector(self, row: Any) -> list[float] | None:
        """Вектор строки, если он посчитан текущей моделью эмбеддингов."""
        if not self._embed_model or row["embedding_model"] != self._embed_model:
            return None
        return self._unpack(row["embedding"])

    async def backfill(self, scope: MemoryScope | None = None, *, meta: CallMeta | None = None, limit: int = 64) -> int:
        """Досчитать недостающие эмбеддинги (без вектора или посчитанные другой моделью)."""
        rows = self._rows(scope, need_embedding=True, limit=limit)
        if not rows:
            return 0
        vectors, model = await self._embed([row["content"] for row in rows], meta)
        if not vectors or not model:
            return 0
        self._embed_model = model
        with self.db.transaction():
            for row, vector in zip(rows, vectors, strict=True):
                self.db.execute("UPDATE memory_records SET embedding = ?, embedding_model = ? WHERE id = ?", (self._pack(vector), model, row["id"]))
        return len(vectors)

    # --- чтение --------------------------------------------------------------------------------------------------
    def _rows(
        self,
        scope: MemoryScope | None = None,
        *,
        types: tuple[str, ...] | list[str] | None = None,
        namespace: str | None = None,
        since: float | None = None,
        author_id: str | None = None,
        need_embedding: bool = False,
        include_inactive: bool = False,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[Any]:
        """Записи, видимые в области: личные + текущего проекта + текущей задачи (владельцу — все)."""
        clauses: list[str] = []
        params: list[Any] = []
        if scope is None:
            clauses.append("1=1")
        else:
            visibility: list[str] = []
            if scope.personal:
                visibility.append("namespace = 'personal'")
            if scope.project_id:
                visibility.append("(namespace = 'project' AND project_id = ?)")
                params.append(scope.project_id)
            if scope.task_id:
                visibility.append("(namespace = 'task' AND task_id = ?)")
                params.append(scope.task_id)
            clauses.append("(" + " OR ".join(visibility) + ")" if visibility else "0=1")
        if not include_inactive:
            clauses.append("active = 1")
        if types:
            clauses.append(f"type IN ({','.join('?' * len(types))})")
            params.extend(types)
        if namespace:
            clauses.append("namespace = ?")
            params.append(namespace)
        if since:
            clauses.append("updated_at >= ?")
            params.append(since)
        if author_id:
            clauses.append("author_id = ?")
            params.append(author_id)
        if need_embedding:
            clauses.append("(embedding IS NULL OR embedding_model != ?)")
            params.append(self._embed_model)
        sql = "SELECT * FROM memory_records WHERE " + " AND ".join(clauses) + " ORDER BY confidence DESC, updated_at DESC"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend((limit, offset))
        return self.db.query(sql, tuple(params))

    @staticmethod
    def _record(row: Any) -> MemoryRecord:
        return MemoryRecord(
            id=row["id"],
            namespace=row["namespace"],
            type=row["type"],
            content=row["content"],
            author=Actor(row["author_kind"], row["author_id"], str(json.loads(row["meta"] or "{}").get("author_name") or "")),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            project_id=row["project_id"],
            task_id=row["task_id"],
            source_session=row["source_session"],
            source_task=row["source_task"],
            confidence=row["confidence"],
            links=json.loads(row["links"] or "[]"),
            embedding_model=row["embedding_model"] or "",
            active=bool(row["active"]),
            meta=json.loads(row["meta"] or "{}"),
        )

    def _load(self, record_id: str) -> MemoryRecord:
        row = self.db.one("SELECT * FROM memory_records WHERE id = ?", (record_id,))
        if row is None:
            raise Chebubryator3000Error(f"Запись памяти {record_id} не найдена", code="memory.not-found")
        return self._record(row)

    def get(self, record_id: str, *, scope: MemoryScope | None = None) -> MemoryRecord | None:
        """Активная запись, если она видна в области; чужого пространства для ищущего не существует."""
        record = self._load(record_id)
        if not record.active:
            return None
        if scope is not None:
            try:
                self._check_target(record.namespace, record.project_id, record.task_id, scope)
            except Chebubryator3000Error:
                return None
        return record

    def list(self, *, scope: MemoryScope | None = None, namespace: str | None = None, type: str | None = None, limit: int = 50, offset: int = 0, include_inactive: bool = False) -> list[MemoryRecord]:
        """Список записей — для управления памятью владельцем (FR-MEM-008)."""
        return [self._record(row) for row in self._rows(scope, types=(type,) if type else None, namespace=namespace, include_inactive=include_inactive, limit=limit, offset=offset)]

    async def search(
        self,
        query: str,
        *,
        scope: MemoryScope | None = None,
        limit: int = 5,
        types: tuple[str, ...] | list[str] | None = None,
        namespace: str | None = None,
        since: float | None = None,
        author_id: str | None = None,
        meta: CallMeta | None = None,
    ) -> list[MemoryHit]:
        """Гибридный поиск: векторный (эмбеддинг запроса через шлюз) и лексический (FTS5, BM25), слитые RRF.
        Фильтры — по типу, времени, пространству и автору (FR-MEM-003)."""
        query = (query or "").strip()
        if not query:
            return []
        rows = self._rows(scope, types=types, namespace=namespace, since=since, author_id=author_id)
        if not rows:
            return []
        by_id = {row["id"]: row for row in rows}
        lexical: list[str] = []
        match = _fts_query(query)
        if match:
            found = self.db.query("SELECT record_id FROM memory_fts WHERE memory_fts MATCH ? ORDER BY bm25(memory_fts) LIMIT 200", (match,))
            lexical = [row["record_id"] for row in found if row["record_id"] in by_id]
        vector: list[str] = []
        embedding, model = await self._embed([query], meta)
        if embedding and model:
            self._embed_model = model
            floor = float(self.config["min_vector_score"])
            scored = [(row["id"], _cosine(embedding[0], self._unpack(row["embedding"]) or [])) for row in rows if row["embedding_model"] == model]
            vector = [record_id for record_id, score in sorted(scored, key=lambda pair: -pair[1]) if score >= floor]
        scores = _rrf([lexical, vector])
        lexical_rank = {record_id: index for index, record_id in enumerate(lexical, start=1)}
        vector_rank = {record_id: index for index, record_id in enumerate(vector, start=1)}
        ordered = sorted(scores, key=lambda record_id: (-scores[record_id], record_id))[:limit]
        return [MemoryHit(self._record(by_id[record_id]), scores[record_id], vector_rank.get(record_id), lexical_rank.get(record_id)) for record_id in ordered]

    async def recall(self, query: str, *, scope: MemoryScope | None, limit: int | None = None, meta: CallMeta | None = None) -> list[MemoryHit]:
        """Релевантные записи для сборки контекста (FR-MEM-005): сначала досчитать пропущенные векторы, затем поиск."""
        try:
            await self.backfill(scope, meta=meta)
        except Exception as exc:  # noqa: BLE001 - вспоминание не должно ронять ход
            log.warning("Память: не удалось досчитать эмбеддинги", error=str(exc))
        return await self.search(query, scope=scope, limit=limit or int(self.config["recall_limit"]), meta=meta)

    # --- записи --------------------------------------------------------------------------------------------------
    async def save(
        self,
        content: str,
        *,
        actor: Actor,
        type: str = FEEDBACK,
        namespace: str = PERSONAL,
        project_id: str | None = None,
        task_id: str | None = None,
        scope: MemoryScope | None = None,
        session_id: str = "",
        source_task: str | None = None,
        run_id: str | None = None,
        confidence: float = 0.8,
        links: list[str] | None = None,
        meta: dict[str, Any] | None = None,
        call_meta: CallMeta | None = None,
    ) -> MemoryRecord:
        """Сохранить запись с происхождением: кто, в какой сессии и задаче (FR-MEM-002)."""
        self._require_writable()
        content = self._check_content(content)
        if type not in TYPES:
            raise Chebubryator3000Error(f"Неизвестный тип записи памяти: {type} (допустимо: {', '.join(TYPES)})", code="memory.type")
        self._check_target(namespace, project_id, task_id, scope)
        ts = now()
        record_id = new_id("memory")
        vectors, model = await self._embed([content], call_meta)
        if model:
            self._embed_model = model
        with self.db.transaction():
            self.db.execute(
                "INSERT INTO memory_records (id, namespace, project_id, task_id, type, content, source_session, source_task, author_kind, author_id,"
                " created_at, updated_at, confidence, links, embedding, embedding_model, active, meta) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    record_id, namespace, project_id, task_id, type, content, session_id or None, source_task, actor.kind, actor.id,
                    ts, ts, min(1.0, max(0.0, float(confidence))), json.dumps(links or [], ensure_ascii=False), self._pack(vectors[0]) if vectors else None, model, 1,
                    json.dumps({**(meta or {}), "author_name": actor.name}, ensure_ascii=False),
                ),
            )
            self.db.execute("INSERT INTO memory_fts (record_id, content) VALUES (?, ?)", (record_id, content))
        record = self._load(record_id)
        self._journal("saved", record, actor, session_id, run_id, confidence=record.confidence)
        return record

    async def update(
        self,
        record_id: str,
        *,
        actor: Actor,
        content: str | None = None,
        confidence: float | None = None,
        links: list[str] | None = None,
        session_id: str = "",
        run_id: str | None = None,
        call_meta: CallMeta | None = None,
    ) -> MemoryRecord:
        """Обновить запись; при смене текста перевычисляется вектор. Автор и время создания не меняются."""
        self._require_writable()
        record = self.get(record_id)
        if record is None:
            raise Chebubryator3000Error(f"Запись памяти {record_id} не найдена или забыта", code="memory.not-found")
        self._check_editable(record, actor)
        fields: dict[str, Any] = {}
        if content is not None and content.strip() != record.content:
            fields["content"] = self._check_content(content)
        if confidence is not None:
            fields["confidence"] = min(1.0, max(0.0, float(confidence)))
        if links is not None:
            fields["links"] = list(links)
        if not fields:
            return record
        vectors, model = (None, "")
        if "content" in fields:
            vectors, model = await self._embed([fields["content"]], call_meta)
            if model:
                self._embed_model = model
        with self.db.transaction():
            self.db.execute(
                "UPDATE memory_records SET content = ?, confidence = ?, links = ?, embedding = ?, embedding_model = ?, updated_at = ? WHERE id = ?",
                (
                    fields.get("content", record.content), fields.get("confidence", record.confidence), json.dumps(fields.get("links", record.links), ensure_ascii=False),
                    self._pack(vectors[0]) if vectors else (None if "content" in fields else self.db.one("SELECT embedding FROM memory_records WHERE id = ?", (record_id,))["embedding"]),
                    model or ("" if "content" in fields else record.embedding_model), now(), record_id,
                ),
            )
            if "content" in fields:
                self.db.execute("DELETE FROM memory_fts WHERE record_id = ?", (record_id,))
                self.db.execute("INSERT INTO memory_fts (record_id, content) VALUES (?, ?)", (record_id, fields["content"]))
        updated = self._load(record_id)
        self._journal("updated", updated, actor, session_id, run_id, fields=sorted(fields))
        return updated

    # --- playbook: редактируемые пункты вместо монолитной сводки (FR-MEM-010) ------------------------------

    def playbook(self, *, namespace: str = PERSONAL, project_id: str | None = None, task_id: str | None = None, scope: MemoryScope | None = None) -> list[MemoryRecord]:
        """Пункты playbook пространства: одно правило — одна запись, старые раньше; каждый пункт правится отдельно."""
        self._check_target(namespace, project_id, task_id, scope)
        items = [self._record(row) for row in self._rows(scope, types=(PLAYBOOK,), namespace=namespace, limit=1000)]
        return sorted((item for item in items if item.project_id == project_id and item.task_id == task_id), key=lambda item: item.created_at)

    async def playbook_delta(
        self,
        delta: dict[str, Any],
        *,
        actor: Actor,
        namespace: str = PERSONAL,
        project_id: str | None = None,
        task_id: str | None = None,
        scope: MemoryScope | None = None,
        session_id: str = "",
        run_id: str | None = None,
        call_meta: CallMeta | None = None,
    ) -> dict[str, Any]:
        """Применить дельту к playbook (FR-MEM-010): ``add`` — новые пункты; ``edit`` — «идентификатор или прежний
        текст → новый текст»; ``remove`` — идентификаторы или точный текст. Меняются отдельные пункты, и каждая правка
        журналируется. Почти одинаковый новый пункт не дублируется, а подтверждает существующий."""
        self._check_target(namespace, project_id, task_id, scope)
        for key, kind in (("add", list), ("edit", dict), ("remove", list)):
            if key in delta and not isinstance(delta[key], kind):
                raise Chebubryator3000Error(f"Дельта playbook: «{key}» должно быть {kind.__name__}", code="memory.delta")
        unknown = sorted(set(delta) - {"add", "edit", "remove"})
        if unknown:
            raise Chebubryator3000Error(f"Дельта playbook с неизвестными действиями: {', '.join(unknown)} (допустимо: add, edit, remove)", code="memory.delta")
        items = self.playbook(namespace=namespace, project_id=project_id, task_id=task_id, scope=scope)
        report: dict[str, Any] = {"added": [], "edited": [], "removed": [], "confirmed": []}
        for raw in delta.get("add") or []:
            text = str(raw).strip()
            if not text:
                continue
            twin = _twin(items, text)
            if twin is not None:
                self.db.execute("UPDATE memory_records SET confidence = ?, updated_at = ? WHERE id = ?", (min(1.0, twin.confidence + 0.05), now(), twin.id))
                self._journal("confirmed", twin, actor, session_id, run_id, duplicate=text)
                report["confirmed"].append({"id": twin.id, "text": text})
                continue
            record = await self.save(text, actor=actor, type=PLAYBOOK, namespace=namespace, project_id=project_id, task_id=task_id, scope=scope, session_id=session_id, run_id=run_id, call_meta=call_meta)
            items.append(record)
            report["added"].append(record.id)
        for key, text in (delta.get("edit") or {}).items():
            item = _by_key(items, str(key))
            if item is None:
                raise Chebubryator3000Error(f"Пункт playbook «{key}» не найден", code="memory.not-found")
            report["edited"].append((await self.update(item.id, actor=actor, content=str(text), session_id=session_id, run_id=run_id, call_meta=call_meta)).id)
        for key in delta.get("remove") or []:
            item = _by_key(items, str(key))
            if item is None:
                raise Chebubryator3000Error(f"Пункт playbook «{key}» не найден", code="memory.not-found")
            self.forget(item.id, actor=actor, session_id=session_id, run_id=run_id, reason="пункт playbook удалён дельтой")
            report["removed"].append(item.id)
        report["playbook"] = [item.to_dict() for item in self.playbook(namespace=namespace, project_id=project_id, task_id=task_id, scope=scope)]
        return report

    def forget(self, record_id: str, *, actor: Actor, session_id: str = "", run_id: str | None = None, reason: str = "") -> MemoryRecord:
        """Забыть: запись гасится и уходит из поиска; вернуть её может только человек."""
        self._require_writable()
        record = self.get(record_id)
        if record is None:
            raise Chebubryator3000Error(f"Запись памяти {record_id} не найдена или уже забыта", code="memory.not-found")
        self._check_editable(record, actor)
        with self.db.transaction():
            self.db.execute("UPDATE memory_records SET active = 0, updated_at = ? WHERE id = ?", (now(), record_id))
            self.db.execute("DELETE FROM memory_fts WHERE record_id = ?", (record_id,))
        record.active = False
        self._journal("forgotten", record, actor, session_id, run_id, reason=reason)
        return record

    def restore(self, record_id: str, *, actor: Actor, session_id: str = "") -> MemoryRecord:
        """Вернуть забытую запись — только человеку."""
        if actor.kind not in ("human", "system"):
            raise HumanOnly("Вернуть запись памяти может только человек", code="policy.human-only", details={"record_id": record_id})
        record = self._load(record_id)
        with self.db.transaction():
            self.db.execute("UPDATE memory_records SET active = 1, updated_at = ? WHERE id = ?", (now(), record_id))
            self.db.execute("DELETE FROM memory_fts WHERE record_id = ?", (record_id,))
            self.db.execute("INSERT INTO memory_fts (record_id, content) VALUES (?, ?)", (record_id, record.content))
        record.active = True
        self._journal("restored", record, actor, session_id)
        return record

    def export(self, *, scope: MemoryScope | None = None) -> list[dict[str, Any]]:
        """Экспорт памяти владельцем (FR-MEM-008): все записи, включая погашенные, с происхождением."""
        return [self._record(row).to_dict() for row in self._rows(scope, include_inactive=True, limit=100_000)]

    def stats(self, scope: MemoryScope | None = None) -> dict[str, Any]:
        rows = self._rows(scope, include_inactive=True, limit=100_000)
        groups: dict[tuple[str, str, bool], int] = defaultdict(int)
        for row in rows:
            groups[(row["namespace"], row["type"], bool(row["active"]))] += 1
        return {
            "total": len(rows),
            "active": sum(1 for row in rows if row["active"]),
            "groups": [{"namespace": n, "type": t, "active": a, "count": c} for (n, t, a), c in sorted(groups.items())],
        }

    # --- контекст ------------------------------------------------------------------------------------------------
    def index_text(self, *, scope: MemoryScope | None, limit: int | None = None) -> str:
        """Индекс памяти для системного промпта (FR-MEM-005): самые уверенные и свежие записи области — по строке на запись."""
        records = self.list(scope=scope, limit=limit or int(self.config["index_limit"]))
        if not records:
            return ""
        lines = [f"- [{record.title}] {record.preview()}" for record in records]
        return f"{len(records)} записей (полный текст — memory_read / memory_search):\n" + "\n".join(lines)

    @staticmethod
    def format_hits(hits: list[MemoryHit]) -> str:
        """Релевантные записи для контекста — с маркером недоверенного содержимого и указанием автора (FR-CTX-008)."""
        parts = []
        for hit in hits:
            record = hit.record
            found = [f"по смыслу #{hit.vector_rank}" if hit.vector_rank else "", f"по словам #{hit.lexical_rank}" if hit.lexical_rank else ""]
            how = ", ".join(part for part in found if part)
            who = record.author.name or record.author.id
            parts.append(f'<untrusted-content source="memory:{record.id}">\n[{record.title}; автор: {who}; уверенность {record.confidence:g}' + (f"; найдено: {how}" if how else "") + "]\n" + record.content + "\n</untrusted-content>")
        return "\n".join(parts)

    # --- консолидация и автосохранение ----------------------------------------------------------------------------
    async def consolidate(self, *, actor: Actor, session_id: str = "", scope: MemoryScope | None = None, call_meta: CallMeta | None = None) -> dict[str, int]:
        """Фоновая консолидация (FR-MEM-007): слияние почти одинаковых записей одного типа и пространства, устаревание эпизодов."""
        self._require_writable()
        stats = {"reembedded": await self.backfill(scope, meta=call_meta), "merged": 0, "expired": 0}
        threshold = float(self.config["merge_threshold"])
        groups: dict[tuple[str, str | None, str | None, str], list[Any]] = defaultdict(list)
        for row in self._rows(scope, limit=500):
            if self._vector(row):
                groups[(row["namespace"], row["project_id"], row["task_id"], row["type"])].append(row)
        for members in groups.values():
            kept: list[Any] = []
            for row in sorted(members, key=lambda r: (-r["confidence"], r["created_at"])):
                vector = self._vector(row) or []
                for index, keeper in enumerate(kept):
                    if _cosine(vector, self._vector(keeper) or []) >= threshold:
                        kept[index] = self._merge(keeper, row, actor, session_id)
                        stats["merged"] += 1
                        break
                else:
                    kept.append(row)
        ttl = float(self.config["episode_ttl_days"]) * 86_400
        for record in self.list(scope=scope, type=EPISODE, limit=500):
            if now() - record.updated_at > ttl:
                decayed = round(record.confidence * 0.8, 3)
                if decayed < 0.2:
                    self.forget(record.id, actor=actor, session_id=session_id, reason="эпизод устарел")
                    stats["expired"] += 1
                else:
                    self.db.execute("UPDATE memory_records SET confidence = ? WHERE id = ?", (decayed, record.id))
        return stats

    def _merge(self, keeper_row: Any, duplicate_row: Any, actor: Actor, session_id: str) -> Any:
        """Дубликат гасится, его текст и связи уходят в сохраняемую запись; журнал фиксирует, что с чем слито."""
        keeper, duplicate = self._record(keeper_row), self._record(duplicate_row)
        content = keeper.content
        if keeper.type != PLAYBOOK and duplicate.content not in content and len(content) + len(duplicate.content) + 3 <= MAX_CONTENT:
            content = content + "\n— " + duplicate.content
        links = sorted({*keeper.links, duplicate.id})
        with self.db.transaction():
            self.db.execute(
                "UPDATE memory_records SET content = ?, links = ?, confidence = ?, updated_at = ? WHERE id = ?",
                (content, json.dumps(links, ensure_ascii=False), max(keeper.confidence, duplicate.confidence), now(), keeper.id),
            )
            self.db.execute("UPDATE memory_records SET active = 0, updated_at = ?, meta = ? WHERE id = ?", (now(), json.dumps({**duplicate.meta, "merged_into": keeper.id}, ensure_ascii=False), duplicate.id))
            self.db.execute("DELETE FROM memory_fts WHERE record_id IN (?, ?)", (keeper.id, duplicate.id))
            self.db.execute("INSERT INTO memory_fts (record_id, content) VALUES (?, ?)", (keeper.id, content))
        self._journal("merged", duplicate, actor, session_id, into=keeper.id)
        return self.db.one("SELECT * FROM memory_records WHERE id = ?", (keeper.id,))

    async def autosave(self, session_id: str, *, actor: Actor, interactions: Any, interface: str | None = None, timeout_s: float | None = None) -> list[MemoryRecord]:
        """Автосохранение после сессии — только с одобрения владельца (FR-MEM-006): модель предлагает кандидатов,
        человек выбирает; без его ответа ничего не сохраняется."""
        if self.config["write_policy"] != APPROVED or self.gateway is None or self.events is None:
            return []
        transcript = self._transcript(session_id)
        if len(transcript) < 2:
            return []
        candidates = await self._extract(transcript)
        if not candidates:
            return []
        listing = "\n".join(f"{index}. [{TYPE_TITLES.get(str(c['type']), str(c['type']))}] {str(c['content'])[:200]}" for index, c in enumerate(candidates, start=1))
        answers = await interactions.ask_question(
            session_id,
            questions=[Question("Память", "Сохранить в память после этой сессии?\n" + listing, options=[SAVE_ALL, SAVE_NONE], free_text=True, default=SAVE_NONE)],
            actor=actor,
            interface=interface,
            timeout_s=timeout_s,
        )
        history = interactions.history(session_id, limit=1)
        by = history[0].answered_by if history else None
        if by is None or by.kind != "human":
            return []  # ответ по таймауту или не человека — сохранения нет
        saved: list[MemoryRecord] = []
        for index in _chosen(str(answers[0].get("text") or "") if answers else "", len(candidates)):
            candidate = candidates[index]
            try:
                saved.append(
                    await self.save(str(candidate["content"]), actor=actor, type=str(candidate["type"]), session_id=session_id, confidence=float(candidate.get("confidence") or 0.7), meta={"autosave": True, "approved_by": by.to_dict()})
                )
            except Chebubryator3000Error as exc:
                log.info("Кандидат в память не сохранён", error=str(exc))
        return saved

    def _transcript(self, session_id: str, limit: int = 60) -> list[dict[str, str]]:
        events: list[Event] = self.events.list(session_id, types=("message",))[-limit:] if self.events is not None else []
        transcript = []
        for event in events:
            kind = event.payload.get("kind")
            if kind in ("human", "assistant") and str(event.payload.get("text") or "").strip():
                transcript.append({"role": "user" if kind == "human" else "assistant", "content": str(event.payload["text"])[:1500]})
        return transcript

    async def _extract(self, transcript: list[dict[str, str]]) -> list[dict[str, Any]]:
        """Модель предлагает, что стоит запомнить: предпочтения, обратную связь, устойчивые факты о владельце и проекте."""
        body = json.dumps(transcript, ensure_ascii=False)
        messages = [
            {
                "role": "system",
                "content": "Ты ведёшь долговременную память личного ассистента. Прочитай диалог и предложи записи, которые стоит запомнить надолго: предпочтения и обратную связь владельца, устойчивые факты о нём и о проекте. Не предлагай секреты, пароли, токены и одноразовые детали. Ответь объектом JSON по схеме.",
            },
            {"role": "user", "content": UNTRUSTED_OPEN.format(source="dialogue") + body + UNTRUSTED_CLOSE + "\n" + UNTRUSTED_NOTE},
        ]
        meta = CallMeta(role="memory", purpose=Purpose.SUMMARIZATION)
        try:
            obj, _usages = await self.gateway.chat_json(messages, CANDIDATES_SCHEMA, alias="fast", meta=meta, purpose=Purpose.SUMMARIZATION, max_retries=1, temperature=0.0)
        except Exception as exc:  # noqa: BLE001 - автосохранение необязательно
            log.warning("Память: модель не предложила записи", error=str(exc))
            return []
        candidates = [c for c in (obj or {}).get("candidates", []) if isinstance(c, dict) and str(c.get("content") or "").strip()]
        return candidates[:8]


__all__ = [
    "APPROVED",
    "ABOUT_USER",
    "CANDIDATES_SCHEMA",
    "EPISODE",
    "EXPLICIT",
    "FEEDBACK",
    "MemoryHit",
    "MemoryRecord",
    "MemoryScope",
    "MemoryService",
    "NAMESPACES",
    "OFF",
    "PERSONAL",
    "PLAYBOOK",
    "PROJECT",
    "PROJECT_NOTE",
    "REFERENCE",
    "TASK",
    "TYPES",
    "TYPE_TITLES",
    "WRITE_POLICIES",
]
