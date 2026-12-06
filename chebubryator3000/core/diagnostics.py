"""Проверки, которые владелец запускает из интерфейса и из CLI одной и той же командой (FR-UI-023).

Эталонный автомат (FR-UI-011): таблица проверочных реплик проходит через ядро в режиме ``automaton`` — без модели;
каждая реплика должна совпасть и пройти проверку кодом, уровень агентности — L0. Функция принимает и ``CoreApi``
(интерфейс: проверка идёт в процессе ядра), и ``RemoteCore`` (CLI).
"""

from __future__ import annotations

from typing import Any

from chebubryator3000.core.automaton import check_reply

WAIT_S = 30.0


async def automaton_report(core: Any, *, cwd: str = "", interface: str = "web") -> dict[str, Any]:
    """Прогнать таблицу реплик через ядро и вернуть отчёт: строки с фактическим ответом и общий итог."""
    rows = await core.automaton_table()
    session = (await core.create_session(cwd=cwd, interface=interface, title="Проверка автомата", mode="automaton"))["id"]
    report: list[dict[str, Any]] = []
    for row in rows:
        if not row["input"]:  # приветствие на пустой ввод: ядро пустых сообщений не принимает — проверка таблицы без хода
            report.append({**row, "actual": "", "level": "L0", "ok": check_reply(row["expected"]) is None})
            continue
        started = await core.submit_message(session, row["input"], interface=interface)
        final = await core.wait_run(started["run_id"], timeout_s=WAIT_S)
        level = (final.get("agency") or {}).get("level")
        report.append({**row, "actual": final["text"], "level": level, "ok": final["text"] == row["expected"] and check_reply(final["text"]) is None and level == "L0"})
    good = all(row["ok"] for row in report)
    return {"ok": good, "rows": report, "session_id": session, "passed": sum(1 for row in report if row["ok"]), "total": len(report)}


def render_automaton(report: dict[str, Any]) -> str:
    lines = [f"  {'✓' if row['ok'] else '✗'} {row['input'] or '(пусто)':<28} → {row['actual']}" + ("" if row["ok"] else f"   (ожидалось: {row['expected']})") for row in report["rows"]]
    return "\n".join(lines) + "\n" + ("все реплики совпали, уровень L0" if report["ok"] else "есть расхождения")


__all__ = ["automaton_report", "render_automaton"]
