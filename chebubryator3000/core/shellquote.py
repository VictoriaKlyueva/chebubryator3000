"""Сборка команды для профиля shell (FR-CORE-019): ядро само запускает команды, составленные из путей и аргументов, —
хуки, код-режим. Одинаковый контракт экранирования для pwsh, bash и zsh."""

from __future__ import annotations


def quote(text: str, profile: str) -> str:
    """Аргумент в одинарных кавычках по правилам профиля: в pwsh ``''`` внутри, в POSIX — ``'\\''``."""
    escaped = text.replace("'", "''") if profile == "pwsh" else text.replace("'", "'\\''")
    return f"'{escaped}'"


def shell_command(command: str | list[str], profile: str, *extra: str) -> str:
    """Команда для shell профиля. Список аргументов собирается с экранированием (каждый аргумент — в кавычках, в pwsh —
    с оператором вызова ``&``), строка — как написана; ``extra`` (путь ко входу) дописывается в конце."""
    if isinstance(command, str):
        return " ".join([command, *(quote(part, profile) for part in extra)])
    parts = [quote(part, profile) for part in (*command, *extra)]
    return "& " + " ".join(parts) if profile == "pwsh" else " ".join(parts)


__all__ = ["quote", "shell_command"]
