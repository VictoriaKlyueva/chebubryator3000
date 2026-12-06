"""Хук-команда для тестов: читает вход JSON (путь — последний аргумент) и отвечает по событию.

- ``tool.pre`` для ``fs_write`` в ``src/`` — код 2 (блок) с причиной; иначе код 0;
- ``user.prompt`` — печатает напоминание (становится контекстом разговора);
- ``tool.post`` — печатает «файл записан: <путь>»;
- ``stop`` — блокирует выход, пока номер попытки не превысит число из ``stop_blocks.txt`` в рабочей папке
  (файла нет — не блокировать никогда);
- ``pre.compact`` — код 2; прочие события — код 0 без вывода.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def main() -> int:
    data = json.loads(Path(sys.argv[-1]).read_text("utf-8"))
    event = data.get("event")
    if event == "tool.pre":
        if data.get("tool") == "fs_write" and str((data.get("args") or {}).get("path") or "").replace("\\", "/").startswith("src/"):
            print("Запись в src запрещена хуком", file=sys.stderr)
            return 2
        return 0
    if event == "user.prompt":
        print("Напоминание: сегодня релиз — коммиты только с префиксом feat:")
        return 0
    if event == "tool.post":
        print(f"файл записан: {(data.get('args') or {}).get('path')}")
        return 0
    if event == "stop":
        limit = Path("stop_blocks.txt")
        allowed = int(limit.read_text("utf-8").strip() or 0) if limit.exists() else 0
        if int(data.get("streak") or 1) <= allowed:
            print("Сначала попроси человека проверить результат", file=sys.stderr)
            return 2
        return 0
    if event == "pre.compact":
        print("Сжатие отложено", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
