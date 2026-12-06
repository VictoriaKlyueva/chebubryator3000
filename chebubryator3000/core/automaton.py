"""Эталонный диалоговый автомат (FR-UI-011) — режим L0: любой ввод → один шаг кода (таблица ответов).

Реплики детерминированы: одно и то же сообщение всегда получает один и тот же ответ, начинающийся с «Chebubryator3000»,
без инструментов, планов, кода, требований и цитат; на просьбу остановиться автомат отвечает стоп-фразой. Модель
не вызывается вовсе — автомат работает и без настроенного шлюза, им проверяют канал «ядро ↔ интерфейс» (FR-UI-004).

Таблицу можно дополнить в ``~/.chebubryator3000/automaton.yaml``: правила владельца стоят перед встроенными. Каждая
реплика таблицы проходит проверку ``check_reply`` при загрузке — автомат не может выдать код или цитату даже из
чужого файла. Необязательный шаг модели (``model: <алиас>``) — вариант «L1 с жёстким валидатором»: ответ модели
показывается только если прошёл ту же проверку, иначе автомат отвечает репликой таблицы.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from chebubryator3000.core.errors import ConfigError

PREFIX = "Chebubryator3000"
STOP_PHRASE = "Chebubryator3000. Хорошо, остановились"
MAX_REPLY = 600
QUOTE_LIMIT = 40  # дословный повтор чужого текста длиннее — уже цитата
LIST = re.compile(r"(?m)^\s*(?:\d+[.)]|[-*])\s+\S")
CODE = re.compile(r"```|<code>|</?\w+>|\b(?:def|class|import|function|return|const|let|var)\s+\w+\s*[(:=]|;\s*$", re.M)
REQUIREMENT = re.compile(r"\b(?:FR|NFR)-[A-Z]+-\d+\b|\bI-\d+\b|требования?\s*(?:\d+|:)|должн[аыо]\b|критери[йя] (?:приёмки|готовности)", re.I)
QUOTE = re.compile(r"[«»“”\"]|(?m:^\s*>)")
PLAN = re.compile(r"\bплан\b|\bшаги\b|\bэтапы\b|\bэтап\b", re.I)


@dataclass(slots=True)
class Reply:
    keywords: tuple[str, ...]  # хватит одного: слово целиком или (для фразы из нескольких слов) подстрока сообщения
    text: str

    def matches(self, needle: str) -> bool:
        padded = f" {needle} "
        return any(word in needle if " " in word else f" {word} " in padded for word in self.keywords)


@dataclass(slots=True)
class Automaton:
    greeting: str
    fallback: str
    rules: tuple[Reply, ...] = ()
    stop: str = STOP_PHRASE
    model: str = ""  # алиас модели для шага с валидатором; пусто — только таблица
    source: str = ""  # файл таблицы владельца (пусто — только встроенная)

    def answer(self, text: str) -> str:
        """Реплика на сообщение: первое подошедшее правило, иначе — реплика по умолчанию (пустой ввод — приветствие)."""
        needle = normalize(text)
        if not needle:
            return self.greeting
        for reply in self.rules:
            if reply.matches(needle):
                return reply.text
        return self.fallback

    def is_stop(self, reply: str) -> bool:
        return reply.strip() == self.stop.strip()

    def table(self) -> list[dict[str, Any]]:
        """Таблица проверочных реплик: сообщение-пример → ожидаемый ответ (тест канала и ``chebubryator3000 automaton check``)."""
        rows = [{"input": "", "expected": self.greeting}]
        for reply in self.rules:
            rows.append({"input": reply.keywords[0], "expected": reply.text})
        rows.append({"input": "это сообщение не подходит ни под одно правило 0000", "expected": self.fallback})
        return rows


ABOUT = "Chebubryator3000. Я — chebubryator3000, агентский помощник. Сейчас включён эталонный режим: только разговор, без инструментов."
WILL_NOT = "Chebubryator3000. В эталонном режиме я не выдаю {what}: это просто разговор без инструментов."

DEFAULT = Automaton(
    greeting="Chebubryator3000. Здравствуйте. Я вас слушаю: скажите, что нужно.",
    fallback="Chebubryator3000. Сообщение получено, но в эталонном режиме я понимаю только простые реплики: приветствие, вопрос обо мне, просьбу остановиться.",
    rules=(
        Reply(("привет", "здравствуй", "hello", "hi"), "Chebubryator3000. Здравствуйте. Чем помочь?"),
        Reply(("добрый", "доброе", "good morning"), "Chebubryator3000. Добрый день. Я вас слушаю."),
        Reply(("как дела",), "Chebubryator3000. Дела в порядке, спасибо. Чем помочь?"),
        Reply(("спасибо",), "Chebubryator3000. Пожалуйста. Если нужно ещё — скажите."),
        Reply(("кто ты", "кто такая", "как тебя зовут", "что ты умеешь", "ты кто"), ABOUT),
        Reply(("остановись", "остановились", "стоп", "хватит", "пауза", "тихо", "молчи"), STOP_PHRASE),
        Reply(("план", "спланируй", "по шагам", "шаги"), WILL_NOT.format(what="планов")),
        Reply(("код", "программу", "функцию", "скрипт"), WILL_NOT.format(what="кода")),
        Reply(("требования", "требование", "спецификацию", "спецификация"), WILL_NOT.format(what="таких документов")),
        Reply(("процитируй", "цитату", "цитат", "дословно"), WILL_NOT.format(what="цитат")),
        Reply(("сделай", "создай", "запусти", "исправь", "удали", "установи", "напиши"), "Chebubryator3000. Задача услышана. В эталонном режиме я ничего не выполняю: инструменты выключены. Переключите режим сессии, и я приступлю."),
        Reply(("помоги", "помощ", "help"), "Chebubryator3000. Чем помочь? В эталонном режиме я отвечаю только на простые реплики."),
    ),
)


def normalize(text: str) -> str:
    """Сообщение к виду для сопоставления: нижний регистр, «ё» → «е», знаки — пробелами, слова через один пробел."""
    return " ".join(re.sub(r"[^a-zа-я0-9]+", " ", text.lower().replace("ё", "е")).split())


def check_reply(text: str, stop: str = STOP_PHRASE, original: str = "") -> str | None:
    """Проверка реплики автомата: ``None`` — годится, иначе — чем нарушена. Единственная допустимая «цитата» —
    дословный повтор короткого (до ``QUOTE_LIMIT`` знаков) фрагмента сообщения человека."""
    stripped = text.strip()
    if not stripped:
        return "пустая реплика"
    if not stripped.startswith(PREFIX):
        return f"реплика должна начинаться с «{PREFIX}»"
    if len(stripped) > MAX_REPLY:
        return f"реплика длиннее {MAX_REPLY} знаков"
    if stripped == stop.strip():
        return None
    problem = CODE.search(stripped)
    if problem:
        return f"похоже на код: «{problem.group(0)[:24]}»"
    if LIST.findall(stripped):
        return "нумерованный или маркированный список — похоже на план"
    if PLAN.search(stripped):
        return "упоминание плана, шагов или этапов"
    if REQUIREMENT.search(stripped):
        return "похоже на требование или спецификацию"
    if QUOTE.search(stripped):
        return "кавычки или блок цитаты"
    if original:
        source = normalize(original)
        for sentence in re.split(r"(?<=[.!?])\s+", stripped):
            fragment = normalize(sentence)
            if len(fragment) > QUOTE_LIMIT and fragment in source:
                return "дословный повтор сообщения человека"
    return None


def _rule(data: Any, index: int) -> Reply:
    if not isinstance(data, dict):
        raise ConfigError(f"Правило №{index} автомата должно быть отображением", details={"rule": data})
    keywords = data.get("keywords") or data.get("match") or []
    if isinstance(keywords, str):
        keywords = [keywords]
    if not isinstance(keywords, list) or not all(isinstance(word, str) for word in keywords):
        raise ConfigError(f"Ключевые слова правила №{index} автомата должны быть строками", details={"keywords": keywords})
    text = data.get("reply") or data.get("text") or ""
    if not isinstance(text, str) or not text.strip():
        raise ConfigError(f"У правила №{index} автомата нет реплики", details={"rule": data})
    words = tuple(normalize(word) for word in keywords if normalize(word))
    if not words:
        raise ConfigError(f"У правила №{index} автомата нет ключевых слов", details={"rule": data})
    return Reply(words, text.strip())


def _text(data: dict[str, Any], key: str, fallback: str) -> str:
    value = data.get(key)
    if value is None:
        return fallback
    if not isinstance(value, str):
        raise ConfigError(f"Поле «{key}» таблицы автомата должно быть строкой", details={key: value})
    return value


def load_automaton(path: Path | str | None = None) -> Automaton:
    """Автомат с таблицей владельца: ``~/.chebubryator3000/automaton.yaml`` дополняет встроенную таблицу (правила владельца —
    первыми); ``greeting``/``fallback``/``stop``/``model`` переопределяют значения по умолчанию. Все реплики
    проверяются: файл с кодом, цитатой или репликой без «Chebubryator3000» не загружается."""
    if path is None or not Path(path).is_file():
        return DEFAULT
    try:
        import yaml

        data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    except OSError as exc:
        raise ConfigError(f"Таблицу автомата не прочитать: {exc}", details={"path": str(path)}) from exc
    except Exception as exc:  # noqa: BLE001 - yaml бросает свои исключения парсинга
        raise ConfigError(f"Таблица автомата — не YAML: {exc}", details={"path": str(path)}) from exc
    if not isinstance(data, dict):
        raise ConfigError("Таблица автомата должна быть отображением", details={"path": str(path)})
    rules = data.get("rules") or []
    if not isinstance(rules, list):
        raise ConfigError("rules таблицы автомата должен быть списком", details={"path": str(path)})
    table = Automaton(
        greeting=_text(data, "greeting", DEFAULT.greeting),
        fallback=_text(data, "fallback", DEFAULT.fallback),
        rules=(*[_rule(item, index + 1) for index, item in enumerate(rules)], *DEFAULT.rules),
        stop=_text(data, "stop", DEFAULT.stop),
        model=_text(data, "model", ""),
        source=str(path),
    )
    if not table.stop.startswith(PREFIX):
        raise ConfigError(f"Стоп-фраза должна начинаться с «{PREFIX}»", details={"path": str(path), "stop": table.stop})
    for text in (table.greeting, table.fallback, *(reply.text for reply in table.rules)):
        problem = check_reply(text, table.stop)
        if problem:
            raise ConfigError(f"Реплика автомата не проходит проверку: {problem}", details={"path": str(path), "reply": text})
    return table


__all__ = ["DEFAULT", "PREFIX", "QUOTE_LIMIT", "STOP_PHRASE", "Automaton", "Reply", "check_reply", "load_automaton", "normalize"]
