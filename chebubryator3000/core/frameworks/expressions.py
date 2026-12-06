"""Безопасный язык выражений для условий рёбер и порогов (FR-FW-017, ADR-0018).

Подмножество Python-выражений: имена с точкой и индексом, литералы, сравнения, логические и арифметические операции,
условное выражение и несколько разрешённых функций. Никаких вызовов произвольного кода, атрибутов с подчёркиванием,
импорта или присваиваний: выражение читает типизированные выходы шагов и ничего не меняет.
"""

from __future__ import annotations

import ast
import operator
from typing import Any

_ALLOWED_FUNCS: dict[str, Any] = {
    "len": len,
    "min": min,
    "max": max,
    "abs": abs,
    "round": round,
    "all": all,
    "any": any,
    "sum": sum,
    "sorted": sorted,
    "str": str,
    "int": int,
    "float": float,
    "bool": bool,
}
_BINARY: dict[type[ast.operator], Any] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
}
_UNARY: dict[type[ast.unaryop], Any] = {ast.Not: operator.not_, ast.USub: operator.neg, ast.UAdd: operator.pos}
_COMPARE: dict[type[ast.cmpop], Any] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
}
MAX_LENGTH = 500


class ExpressionError(ValueError):
    """Выражение нельзя разобрать или вычислить в данном контексте."""


def problem(expression: str) -> str | None:
    """Статическая проверка: ``None``, если выражение допустимо, иначе описание проблемы."""
    try:
        tree = ast.parse(expression, mode="eval")
    except (SyntaxError, ValueError, TypeError, RecursionError) as exc:
        return f"не разбирается: {exc}"
    try:
        _check(tree.body)
    except ExpressionError as exc:
        return str(exc)
    return None


def names(expression: str) -> set[str]:
    """Корневые имена, которые выражение читает из контекста."""
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError:
        return set()
    return {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id not in _ALLOWED_FUNCS}


def references(expression: str) -> set[tuple[str, ...]]:
    """Пути чтения ``узел.поле.подполе``: для проверки, что условие ссылается только на объявленные поля выходов (ADR-0018)."""
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError:
        return set()
    found: set[tuple[str, ...]] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        parts: list[str] = [node.attr]
        current: ast.AST = node.value
        while isinstance(current, ast.Attribute):
            parts.append(current.attr)
            current = current.value
        if isinstance(current, ast.Name) and current.id not in _ALLOWED_FUNCS:
            found.add((current.id, *reversed(parts)))
    return found


def evaluate(expression: str, context: dict[str, Any]) -> Any:
    """Вычислить выражение над контекстом. Неизвестное имя — ошибка: условие считается невыполненным вызывающим кодом."""
    if len(expression) > MAX_LENGTH:
        raise ExpressionError("Выражение слишком длинное")
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as exc:
        raise ExpressionError(f"Выражение не разбирается: {exc}") from exc
    try:
        return _eval(tree.body, context)
    except ExpressionError:
        raise
    except (TypeError, KeyError, IndexError, AttributeError, ZeroDivisionError) as exc:
        raise ExpressionError(f"Не удалось вычислить «{expression}»: {type(exc).__name__}: {exc}") from exc


def truthy(expression: str, context: dict[str, Any]) -> bool:
    """Условие выполнено? Ошибка вычисления (нет имени, несравнимые типы) — условие не выполнено."""
    try:
        return bool(evaluate(expression, context))
    except ExpressionError:
        return False


# --- проверка структуры ---------------------------------------------------------------------------------------------


def _check(node: ast.AST) -> None:
    if isinstance(node, ast.Constant):
        return
    if isinstance(node, ast.Name):
        if node.id.startswith("_"):
            raise ExpressionError(f"Имена с подчёркиванием не допускаются: {node.id}")
        return
    if isinstance(node, ast.Attribute):
        if node.attr.startswith("_"):
            raise ExpressionError(f"Обращение к служебному атрибуту: {node.attr}")
        _check(node.value)
        return
    if isinstance(node, ast.Subscript):
        _check(node.value)
        _check(node.slice)
        return
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        for item in node.elts:
            _check(item)
        return
    if isinstance(node, ast.Dict):
        for key in node.keys:
            if key is not None:
                _check(key)
        for value in node.values:
            _check(value)
        return
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
        _check(node.operand)
        return
    if isinstance(node, ast.BoolOp) and isinstance(node.op, (ast.And, ast.Or)):
        for value in node.values:
            _check(value)
        return
    if isinstance(node, ast.Compare):
        _check(node.left)
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            if type(op) not in _COMPARE:
                raise ExpressionError(f"Операция сравнения не поддерживается: {type(op).__name__}")
            _check(comparator)
        return
    if isinstance(node, ast.BinOp) and type(node.op) in _BINARY:
        _check(node.left)
        _check(node.right)
        return
    if isinstance(node, ast.IfExp):
        _check(node.test)
        _check(node.body)
        _check(node.orelse)
        return
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in _ALLOWED_FUNCS:
            raise ExpressionError("Вызывать можно только len, min, max, abs, round, all, any, sum, sorted, str, int, float, bool")
        if node.keywords:
            raise ExpressionError("Именованные аргументы не поддерживаются")
        for arg in node.args:
            _check(arg)
        return
    raise ExpressionError(f"Конструкция не поддерживается: {type(node).__name__}")


# --- вычисление ------------------------------------------------------------------------------------------------------


def _eval(node: ast.AST, context: dict[str, Any]) -> Any:
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id not in context:
            raise ExpressionError(f"В контексте нет «{node.id}»")
        return context[node.id]
    if isinstance(node, ast.Attribute):
        return _getattr(_eval(node.value, context), node.attr)
    if isinstance(node, ast.Subscript):
        return _eval(node.value, context)[_eval(node.slice, context)]
    if isinstance(node, ast.Tuple):
        return tuple(_eval(item, context) for item in node.elts)
    if isinstance(node, ast.List):
        return [_eval(item, context) for item in node.elts]
    if isinstance(node, ast.Set):
        return {_eval(item, context) for item in node.elts}
    if isinstance(node, ast.Dict):
        return {(_eval(key, context) if key is not None else None): _eval(value, context) for key, value in zip(node.keys, node.values, strict=True)}
    if isinstance(node, ast.UnaryOp):
        return _UNARY[type(node.op)](_eval(node.operand, context))
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            result = True
            for value in node.values:
                result = _eval(value, context)
                if not result:
                    return result
            return result
        for value in node.values:
            result = _eval(value, context)
            if result:
                return result
        return result
    if isinstance(node, ast.Compare):
        left = _eval(node.left, context)
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            right = _eval(comparator, context)
            if not _COMPARE[type(op)](left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.BinOp):
        return _BINARY[type(node.op)](_eval(node.left, context), _eval(node.right, context))
    if isinstance(node, ast.IfExp):
        return _eval(node.body, context) if _eval(node.test, context) else _eval(node.orelse, context)
    if isinstance(node, ast.Call):
        args = [_eval(arg, context) for arg in node.args]
        return _ALLOWED_FUNCS[node.func.id](*args)  # type: ignore[attr-defined]
    raise ExpressionError(f"Конструкция не поддерживается: {type(node).__name__}")


def _getattr(value: Any, name: str) -> Any:
    if name.startswith("_"):
        raise ExpressionError(f"Обращение к служебному атрибуту: {name}")
    if isinstance(value, dict):
        if name not in value:
            raise ExpressionError(f"В объекте нет поля «{name}»")
        return value[name]
    if hasattr(value, name) and not callable(getattr(value, name)):
        return getattr(value, name)
    raise ExpressionError(f"У значения нет поля «{name}»")


__all__ = ["ExpressionError", "evaluate", "names", "problem", "references", "truthy"]
