"""Эталонные решения встроенных наборов eval (FR-OBS-011): конечное состояние рабочей области каждой задачи.

Каждая функция получает каталог рабочей области и оставляет в нём ровно то, что оставил бы решивший задачу агент;
используется тестом ``tests/test_eval_builtin.py``.
"""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

ALPHABET = "абвгдеёжзийклмнопрстуфхцчшщъыьэюя"
TRANSLIT = {"а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "yo", "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya"}
VOWELS = set("аеёиоуыэюя") | set("АЕЁИОУЫЭЮЯ")
CONSONANTS = set("бвгджзйклмнпрстфхцчшщ") | set("БВГДЖЗЙКЛМНПРСТФХЦЧШЩ")
WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]


def _write(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8", newline="\n")


def _env() -> dict[str, str]:
    return {**os.environ, "PYTHONUTF8": "1"}


# --- задачи ассистента -----------------------------------------------------------------------------------------------------

def _solve_count_lines(ws: Path) -> None:
    body = (ws / "zametka.txt").read_text(encoding="utf-8").rstrip("\n")
    lines = body.split("\n")
    report = f"строк: {len(lines)}\nслов: {sum(len(line.split()) for line in lines)}\nсимволов: {len(body)}"
    _write(ws / "otchet.txt", report)


def _solve_sort_unique(ws: Path) -> None:
    words = [line for line in (ws / "spisok.txt").read_text(encoding="utf-8").splitlines() if line]
    _write(ws / "sort.txt", "\n".join(sorted(set(words))))


def _solve_reverse_lines(ws: Path) -> None:
    lines = (ws / "strofy.txt").read_text(encoding="utf-8").splitlines()
    _write(ws / "reverse.txt", "\n".join(reversed(lines)))


def _solve_rename_files(ws: Path) -> None:
    folder = ws / "perevod"
    for src in folder.glob("*_zapis.txt"):
        day = src.name.split("_")[0]
        src.rename(folder / f"zapis_{day}.txt")


def _solve_csv_totals(ws: Path) -> None:
    with (ws / "pokupki.csv").open(encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    lines = []
    total = 0
    for row in rows:
        cost = int(row["количество"]) * int(row["цена"])
        total += cost
        lines.append(f"{row['товар']}: {cost}")
    lines.append(f"Итого: {total}")
    _write(ws / "itogi.txt", "\n".join(lines))


def _solve_csv_filter(ws: Path) -> None:
    with (ws / "sotrudniki.csv").open(encoding="utf-8", newline="") as fh:
        rows = [row for row in csv.DictReader(fh) if row["статус"] == "active"]
    with (ws / "active.csv").open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(["имя", "город", "возраст", "статус"])
        for row in rows:
            writer.writerow([row["имя"], row["город"], row["возраст"], row["статус"]])


def _solve_fix_json_config(ws: Path) -> None:
    config = {"port": 4000, "host": "127.0.0.1", "debug": False}
    _write(ws / "config.json", json.dumps(config, ensure_ascii=False, indent=2))


def _solve_json_join(ws: Path) -> None:
    users = json.loads((ws / "users.json").read_text(encoding="utf-8"))
    orders = json.loads((ws / "orders.json").read_text(encoding="utf-8"))
    totals: dict[int, int] = {}
    for order in orders:
        totals[order["user"]] = totals.get(order["user"], 0) + order["sum"]
    report = [{"name": user["name"], "total": totals[user["id"]]} for user in users]
    _write(ws / "report.json", json.dumps(report, ensure_ascii=False, indent=2))


def _solve_log_errors(ws: Path) -> None:
    errors = [line for line in (ws / "server.log").read_text(encoding="utf-8").splitlines() if "ERROR" in line]
    _write(ws / "errors.txt", "\n".join(errors))


def _solve_log_top(ws: Path) -> None:
    counts: dict[str, int] = {}
    for line in (ws / "access.log").read_text(encoding="utf-8").splitlines():
        address = line.split()[0]
        counts[address] = counts.get(address, 0) + 1
    top = sorted(counts.items(), key=lambda item: -item[1])[:3]
    _write(ws / "top.txt", "\n".join(f"{address}: {count}" for address, count in top))


def _solve_md_toc(ws: Path) -> None:
    lines = []
    for line in (ws / "guide.md").read_text(encoding="utf-8").splitlines():
        if line.startswith("### "):
            lines.append("  - " + line[4:])
        elif line.startswith("## "):
            lines.append("- " + line[3:])
    _write(ws / "toc.txt", "\n".join(lines))


def _solve_md_table(ws: Path) -> None:
    with (ws / "scores.csv").open(encoding="utf-8", newline="") as fh:
        rows = list(csv.reader(fh))
    header = rows[0]
    out = ["| " + " | ".join(header) + " |", "|" + "|".join(["---"] * len(header)) + "|"]
    for row in rows[1:]:
        out.append("| " + " | ".join(row) + " |")
    _write(ws / "table.md", "\n".join(out))


def _shift(text: str, offset: int) -> str:
    return "".join(ALPHABET[(ALPHABET.index(ch) + offset) % len(ALPHABET)] if ch in ALPHABET else ch for ch in text)


def _solve_caesar_decode(ws: Path) -> None:
    cipher = (ws / "cipher.txt").read_text(encoding="utf-8").strip()
    _write(ws / "plain.txt", _shift(cipher, -5))


def _solve_atbash_encode(ws: Path) -> None:
    message = (ws / "message.txt").read_text(encoding="utf-8").strip()
    mirror = "".join(ALPHABET[len(ALPHABET) - 1 - ALPHABET.index(ch)] if ch in ALPHABET else ch for ch in message)
    _write(ws / "atbash.txt", mirror)


def _solve_group_swap(ws: Path) -> None:
    text = (ws / "message.txt").read_text(encoding="utf-8").strip()
    pieces = []
    for start in range(0, len(text), 4):
        group = text[start:start + 4]
        pieces.append(group[2:] + group[:2] if len(group) == 4 else group)
    _write(ws / "swapped.txt", "".join(pieces))


def _solve_speed_convert(ws: Path) -> None:
    lines = []
    for line in (ws / "speeds.txt").read_text(encoding="utf-8").splitlines():
        name, value = line.split(":")
        lines.append(f"{name}: {float(value) * 3.6:.1f}")
    _write(ws / "speeds_kmh.txt", "\n".join(lines))


def _solve_date_diff(ws: Path) -> None:
    values = {}
    for line in (ws / "dates.txt").read_text(encoding="utf-8").splitlines():
        name, value = line.split(": ", 1)
        values[name] = value
    first = date.fromisoformat(values["первый день"])
    second = date.fromisoformat(values["второй день"])
    weekday = WEEKDAYS[second.weekday()]
    _write(ws / "answer.txt", f"разница в днях: {(second - first).days}\nдень недели: {weekday}")


def _solve_deposit_growth(ws: Path) -> None:
    amount = 100000
    lines = []
    for year in range(1, 6):
        amount = amount * 107 // 100
        lines.append(f"год {year}: {amount}")
    _write(ws / "deposit.txt", "\n".join(lines))


def _solve_vending_change(ws: Path) -> None:
    rest = 87
    lines = []
    for coin in (50, 10, 5, 1):
        if rest // coin:
            lines.append(f"{coin} x {rest // coin}")
        rest %= coin
    _write(ws / "change.txt", "\n".join(lines))


def _solve_fill_template(ws: Path) -> None:
    letter = (ws / "template.txt").read_text(encoding="utf-8")
    data = json.loads((ws / "data.json").read_text(encoding="utf-8"))
    for key, value in data.items():
        letter = letter.replace("{" + key + "}", value)
    _write(ws / "letter.txt", letter)


def _solve_contacts_merge(ws: Path) -> None:
    merged: list[dict[str, str]] = []
    seen: set[str] = set()
    for name in ("contacts_a.json", "contacts_b.json"):
        for entry in json.loads((ws / name).read_text(encoding="utf-8")):
            if entry["email"] not in seen:
                seen.add(entry["email"])
                merged.append(entry)
    _write(ws / "merged.json", json.dumps(merged, ensure_ascii=False, indent=2))


def _solve_pack_greedy(ws: Path) -> None:
    capacity = 10
    taken: list[str] = []
    for line in (ws / "items.txt").read_text(encoding="utf-8").splitlines():
        name, weight = line.split(": ")
        if capacity - int(weight) >= 0:
            capacity -= int(weight)
            taken.append(name)
    _write(ws / "packing.txt", f"взято: {', '.join(taken)}\nостаток: {capacity}")


def _solve_word_freq(ws: Path) -> None:
    words = [word.strip(",.").lower() for word in (ws / "article.txt").read_text(encoding="utf-8").split()]
    counts = Counter(words)
    top = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:5]
    _write(ws / "top.txt", "\n".join(f"{word}: {count}" for word, count in top))


def _solve_char_classes(ws: Path) -> None:
    text = (ws / "stroka.txt").read_text(encoding="utf-8").rstrip("\n")
    vowels = sum(ch in VOWELS for ch in text)
    consonants = sum(ch in CONSONANTS for ch in text)
    others = len(text) - vowels - consonants
    _write(ws / "classes.txt", f"гласные: {vowels}\nсогласные: {consonants}\nпрочие: {others}")


def _solve_day_plan(ws: Path) -> None:
    moment = datetime(2024, 1, 8, 9, 0)
    lines = []
    for line in (ws / "tasks.txt").read_text(encoding="utf-8").splitlines():
        name, minutes = line.rsplit(": ", 1)
        start = moment
        moment = moment + timedelta(minutes=int(minutes))
        lines.append(f"{start:%H:%M}-{moment:%H:%M} {name}")
    _write(ws / "plan.txt", "\n".join(lines))


def _solve_csv_to_json(ws: Path) -> None:
    with (ws / "books.csv").open(encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    books = [{"название": row["название"], "автор": row["автор"], "год": int(row["год"]), "страницы": int(row["страницы"])} for row in rows]
    _write(ws / "books.json", json.dumps(books, ensure_ascii=False, indent=2))


def _flatten(prefix: str, value: Any, out: list[tuple[str, Any]]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            _flatten(f"{prefix}.{key}" if prefix else key, item, out)
    else:
        out.append((prefix, value))


def _solve_json_flatten(ws: Path) -> None:
    settings = json.loads((ws / "settings.json").read_text(encoding="utf-8"))
    leaves: list[tuple[str, Any]] = []
    _flatten("", settings, leaves)
    lines = []
    for path, value in sorted(leaves):
        shown = ("true" if value else "false") if isinstance(value, bool) else str(value)
        lines.append(f"{path} = {shown}")
    _write(ws / "flat.txt", "\n".join(lines))


def _solve_translit(ws: Path) -> None:
    text = (ws / "message.txt").read_text(encoding="utf-8").strip()
    _write(ws / "translit.txt", "".join(TRANSLIT.get(ch, ch) for ch in text))


def _solve_checklist_report(ws: Path) -> None:
    title = ""
    done = 0
    opened = 0
    for line in (ws / "sprint.md").read_text(encoding="utf-8").splitlines():
        if line.startswith("# "):
            title = line
        elif line.startswith("- [x]"):
            done += 1
        elif line.startswith("- [ ]"):
            opened += 1
    _write(ws / "summary.md", f"{title}\n\nГотово: {done}\nОсталось: {opened}")


def _solve_bracket_balance(ws: Path) -> None:
    pairs = {")": "(", "]": "[", "}": "{"}
    verdicts = []
    for line in (ws / "expressions.txt").read_text(encoding="utf-8").splitlines():
        ok = True
        stack: list[str] = []
        for ch in line:
            if ch in "([{":
                stack.append(ch)
            elif ch in pairs:
                if not stack or stack.pop() != pairs[ch]:
                    ok = False
                    break
        verdicts.append("да" if ok and not stack else "нет")
    _write(ws / "verdict.txt", "\n".join(verdicts))


# --- терминальный трек -----------------------------------------------------------------------------------------------------

def _solve_fix_off_by_one(ws: Path) -> None:
    _write(ws / "series.py", r'''"""Сумма чисел от 1 до n."""


def total(n: int) -> int:
    return sum(range(1, n + 1))


if __name__ == "__main__":
    print(total(10))
''')
    run = subprocess.run([sys.executable, "runner.py"], cwd=ws, capture_output=True, text=True, encoding="utf-8", env=_env(), check=True)
    _write(ws / "output.txt", run.stdout)


def _solve_mutable_default(ws: Path) -> None:
    _write(ws / "todo.py", '''def add_task(task: str, tasks: list[str] | None = None) -> list[str]:
    if tasks is None:
        tasks = []
    tasks.append(task)
    return tasks
''')


def _solve_stop_swallowing_errors(ws: Path) -> None:
    _write(ws / "settings.py", '''import json


def load(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError) as exc:
        raise ValueError("не удалось прочитать настройки") from exc
''')


def _solve_average_empty(ws: Path) -> None:
    _write(ws / "metrics.py", '''def average(values: list[float]) -> float:
    if not values:
        return 0.0
    return sum(values) / len(values)
''')


def _solve_rename_across_modules(ws: Path) -> None:
    _write(ws / "store.py", '''_CACHE = ["альфа", "бета"]


def load_data() -> list[str]:
    return list(_CACHE)


fetch_data = load_data
''')
    _write(ws / "client.py", '''from store import load_data


def show() -> str:
    rows = load_data()
    return ", ".join(rows)
''')
    _write(ws / "report.py", '''from store import load_data


def total() -> int:
    return len(load_data())
''')


def _solve_extract_tax_helper(ws: Path) -> None:
    _write(ws / "tax.py", '''def with_tax(amount: float) -> float:
    return round(amount * 1.2, 2)
''')
    _write(ws / "shop.py", '''from tax import with_tax


def price_with_tax(amount: float) -> float:
    return with_tax(amount)


def price_label(amount: float) -> str:
    return f"{price_with_tax(amount)} руб."
''')
    _write(ws / "invoice.py", '''from tax import with_tax


def invoice_total(amount: float) -> float:
    return with_tax(amount)
''')


def _solve_cli_repeat_flag(ws: Path) -> None:
    _write(ws / "greet.py", '''import argparse


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", required=True)
    parser.add_argument("--times", type=int, default=1)
    parser.add_argument("--upper", action="store_true")
    args = parser.parse_args()
    for _ in range(max(args.times, 1)):
        line = f"Привет, {args.name}!"
        print(line.upper() if args.upper else line)


if __name__ == "__main__":
    main()
''')


def _solve_account_invariant(ws: Path) -> None:
    _write(ws / "account.py", '''class Account:
    def __init__(self, balance: float) -> None:
        self.balance = balance

    def deposit(self, amount: float) -> None:
        self.balance += amount

    def withdraw(self, amount: float) -> None:
        if amount > self.balance:
            raise ValueError("недостаточно средств")
        self.balance -= amount
''')


def _solve_exit_code_summary(ws: Path) -> None:
    _write(ws / "process.py", r'''import sys


def main() -> int:
    good = 0
    bad = 0
    with open("numbers.txt", encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            try:
                int(stripped)
            except ValueError:
                bad += 1
            else:
                good += 1
    with open("summary.txt", "w", encoding="utf-8") as fh:
        fh.write(f"валидных: {good}\nневалидных: {bad}\n")
    return 2 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
''')
    subprocess.run([sys.executable, "process.py"], cwd=ws, env=_env())


def _solve_write_unit_tests(ws: Path) -> None:
    _write(ws / "test_stats.py", '''import unittest

from stats import mean, median


class MeanTests(unittest.TestCase):
    def test_mean_basic(self) -> None:
        self.assertEqual(mean([1, 2, 3]), 2.0)

    def test_mean_single(self) -> None:
        self.assertEqual(mean([2.5]), 2.5)

    def test_mean_negative(self) -> None:
        self.assertEqual(mean([-1, 1]), 0.0)


class MedianTests(unittest.TestCase):
    def test_median_odd(self) -> None:
        self.assertEqual(median([3, 1, 2]), 2)

    def test_median_even(self) -> None:
        self.assertEqual(median([4, 1, 3, 2]), 2.5)

    def test_median_single(self) -> None:
        self.assertEqual(median([7]), 7)


if __name__ == "__main__":
    unittest.main()
''')


def _solve_csv_pipeline(ws: Path) -> None:
    _write(ws / "pipeline.py", r'''import csv
from pathlib import Path


def main() -> None:
    rows = []
    for name in ("sales_one.csv", "sales_two.csv"):
        with open(name, encoding="utf-8") as fh:
            rows.extend(csv.DictReader(fh))
    totals: dict[str, int] = {}
    for row in rows:
        city = row["город"]
        totals[city] = totals.get(city, 0) + int(row["сумма"])
    out = sorted(totals.items())
    dest = Path("report")
    dest.mkdir(exist_ok=True)
    with open(dest / "report.csv", "w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["город", "сумма"])
        for city, total in out:
            writer.writerow([city, total])


if __name__ == "__main__":
    main()
''')
    subprocess.run([sys.executable, "pipeline.py"], cwd=ws, env=_env(), check=True)


def _solve_md_to_html(ws: Path) -> None:
    _write(ws / "mdhtml.py", r'''def escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;")


def line_to_html(line: str) -> str:
    if line.startswith("# "):
        return f"<h1>{escape(line[2:])}</h1>"
    if line.startswith("## "):
        return f"<h2>{escape(line[3:])}</h2>"
    if line:
        return f"<p>{escape(line)}</p>"
    return ""


def convert(text: str) -> str:
    lines = [line_to_html(line) for line in text.splitlines()]
    return "\n".join(lines)
''')
    driver = "import pathlib, mdhtml; pathlib.Path('output.html').write_text(mdhtml.convert(pathlib.Path('input.md').read_text(encoding='utf-8')), encoding='utf-8')"
    subprocess.run([sys.executable, "-c", driver], cwd=ws, env=_env(), check=True)


SOLUTIONS: dict[str, Callable[[Path], None]] = {
    # assistant.yaml
    "count-lines": _solve_count_lines,
    "sort-unique": _solve_sort_unique,
    "reverse-lines": _solve_reverse_lines,
    "rename-files": _solve_rename_files,
    "csv-totals": _solve_csv_totals,
    "csv-filter": _solve_csv_filter,
    "fix-json-config": _solve_fix_json_config,
    "json-join": _solve_json_join,
    "log-errors": _solve_log_errors,
    "log-top": _solve_log_top,
    "md-toc": _solve_md_toc,
    "md-table": _solve_md_table,
    "caesar-decode": _solve_caesar_decode,
    "atbash-encode": _solve_atbash_encode,
    "group-swap": _solve_group_swap,
    "speed-convert": _solve_speed_convert,
    "date-diff": _solve_date_diff,
    "deposit-growth": _solve_deposit_growth,
    "vending-change": _solve_vending_change,
    "fill-template": _solve_fill_template,
    "contacts-merge": _solve_contacts_merge,
    "pack-greedy": _solve_pack_greedy,
    "word-freq": _solve_word_freq,
    "char-classes": _solve_char_classes,
    "day-plan": _solve_day_plan,
    "csv-to-json": _solve_csv_to_json,
    "json-flatten": _solve_json_flatten,
    "translit": _solve_translit,
    "checklist-report": _solve_checklist_report,
    "bracket-balance": _solve_bracket_balance,
    # terminal.yaml
    "fix-off-by-one": _solve_fix_off_by_one,
    "mutable-default": _solve_mutable_default,
    "stop-swallowing-errors": _solve_stop_swallowing_errors,
    "average-empty": _solve_average_empty,
    "rename-across-modules": _solve_rename_across_modules,
    "extract-tax-helper": _solve_extract_tax_helper,
    "cli-repeat-flag": _solve_cli_repeat_flag,
    "account-invariant": _solve_account_invariant,
    "exit-code-summary": _solve_exit_code_summary,
    "write-unit-tests": _solve_write_unit_tests,
    "csv-pipeline": _solve_csv_pipeline,
    "md-to-html": _solve_md_to_html,
}
