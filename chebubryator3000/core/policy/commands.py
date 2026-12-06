"""Разбор shell-команды и классификация эффекта — детерминированная ступень D0/D1.

Гейт должен видеть все пути: классификатор разбирает составные команды и заглядывает сквозь обёртки (``bash -c``,
``python -c``, ``psql -f``, ``sudo``, ``env``, ``xargs``, ``find -exec``, подстановки ``$(...)``), поэтому
``Bash(rm *)`` не обходится через ``/bin/rm`` или ``bash -c 'rm …'`` (FR-ROLE-015).

Шкала эффекта для команд:
* ``read`` — только читает (``ls``, ``cat``, ``git status``);
* ``additive`` — создаёт, ничего не удаляя (``mkdir``, ``git push``);
* ``modify`` — меняет или удаляет внутри рабочей области (откат по снимку хода);
* ``destroy`` — удаление вне рабочей области, принудительная перезапись удалённой истории — всегда человек.
Неизвестное (код внутри ``-c``, недоступный файл сценария, неизвестная команда) — риск ``UNKNOWN`` → спросить.
"""

from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from chebubryator3000.core.risk import EFFECT_TITLES, Effect, RiskLevel
from chebubryator3000.core.tools.gitignore import translate_glob

READ_ONLY: frozenset[str] = frozenset(
    {
        "ls", "cat", "head", "tail", "less", "more", "grep", "egrep", "fgrep", "rg", "ag", "wc", "pwd", "echo", "printf",
        "which", "where", "whereis", "type", "command", "file", "stat", "du", "df", "tree", "diff", "cmp", "sort", "uniq", "cut", "tr",
        "date", "whoami", "uname", "ps", "jq", "true", "false", "test", "[", "basename", "dirname", "realpath", "readlink",
        "sha256sum", "md5sum", "sha1sum", "env", "printenv", "id", "hostname", "nproc", "lsof", "seq", "nl", "strings",
        "xxd", "od", "tac", "comm", "git", "awk", "gawk", "sed", "find", "sqlite3",
        "cd", "pushd", "popd", "exit", "export", "set", "unset", "source", "alias", "shift", "set-location", "sl",
        "get-childitem", "gci", "dir", "get-content", "gc", "select-string", "sls", "get-item", "get-location", "get-date",
        "write-output", "write-host", "test-path", "get-filehash", "measure-object", "get-command", "findstr",
    }
)

ADDITIVE: frozenset[str] = frozenset({"mkdir", "touch", "md", "cp", "copy", "copy-item", "cpi", "new-item", "ni", "tee"})

MODIFYING: frozenset[str] = frozenset(
    {
        "mv", "move", "move-item", "mi", "rename", "rename-item", "rni", "chmod", "chown", "chgrp", "attrib", "icacls",
        "python", "python3", "py", "pip", "pip3", "uv", "npm", "npx", "pnpm", "yarn", "bun", "node", "pytest", "ruff",
        "mypy", "pyright", "make", "cmake", "ninja", "cargo", "go", "dotnet", "gradle", "mvn", "gcc", "g++", "clang",
        "tar", "zip", "unzip", "gzip", "gunzip", "7z", "patch", "perl", "ruby", "php", "java", "docker", "podman",
        "pipx", "poetry", "twine", "set-content", "sc", "add-content", "ac", "out-file", "expand-archive",
        "compress-archive", "invoke-webrequest", "iwr", "invoke-restmethod", "irm", "curl", "wget", "ssh", "scp",
        "rsync", "psql", "mysql", "redis-cli", "openspec", "chebubryator3000",
        # сборка, документация, линтеры и тестовые прогоны — обычная работа агента, всё внутри песочницы
        "mkdocs", "sphinx-build", "sphinx-apidoc", "pandoc", "eslint", "prettier", "tsc", "vitest", "jest", "deno",
        "vite", "webpack", "rollup", "esbuild", "black", "isort", "flake8", "autopep8", "coverage", "tox", "nox",
        "hatch", "pdm", "conda", "mamba", "swift", "swiftc", "rustc", "rustup", "clang-format", "clang-tidy",
        "cmake-format", "meson", "bazel", "ant", "sbt", "xcodebuild", "jar", "javac", "kotlinc", "dart", "flutter",
        "gdb", "objdump", "ar", "ld", "nasm", "bison", "flex", "libtool", "pkg-config", "autoconf", "automake",
        "ansible", "helm", "kubectl", "terraform", "vagrant", "ffmpeg", "convert", "magick", "pdflatex", "xelatex",
        "bibtex", "litellm", "litellm-proxy", "msbuild", "nuget", "pyinstaller", "cython", "cythonize", "nuitka",
    }
)

DELETING: frozenset[str] = frozenset({"rm", "rmdir", "del", "erase", "rd", "remove-item", "ri", "unlink", "shred", "truncate"})

SHELL_WRAPPERS: dict[str, tuple[str, ...]] = {
    "bash": ("-c",),
    "sh": ("-c",),
    "zsh": ("-c",),
    "dash": ("-c",),
    "ksh": ("-c",),
    "pwsh": ("-command", "-c"),
    "powershell": ("-command",),
    "cmd": ("/c", "/k"),
    "nu": ("-c",),
    "fish": ("-c",),
}

INLINE_CODE: dict[str, tuple[str, ...]] = {
    "python": ("-c",),
    "python3": ("-c",),
    "py": ("-c",),
    "node": ("-e", "--eval"),
    "perl": ("-e",),
    "ruby": ("-e",),
    "php": ("-r",),
    "lua": ("-e",),
}

SCRIPT_SUFFIXES: tuple[str, ...] = (".py", ".sh", ".bash", ".zsh", ".ps1", ".js", ".pl", ".rb", ".php", ".lua")

WRAPPER_OPTIONS: frozenset[str] = frozenset({"sudo", "doas", "nohup", "time", "command", "exec", "builtin", "start", "call"})

REDIRECT = "__redirect__"  # особая команда: запись в файл через перенаправление
_MARK = "\x00"  # метка такой части при разборе
NULL_DEVICES: tuple[str, ...] = ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/zero", "/dev/full", "/dev/tty", "/dev/random", "/dev/urandom", "/dev/fd/", "/proc/self/fd/")
TEMP_ROOTS: tuple[str, ...] = ("/tmp/", "/var/tmp/")  # временное пространство песочницы: файл в нём ничего не ломает

KEYWORDS: frozenset[str] = frozenset({"then", "else", "do", "done", "fi", "esac", "if", "while", "until", "for", "in", "{", "}", "!"})

DESTRUCTIVE_SQL = re.compile(
    r"\b(drop\s+(table|database|schema|index|view|role)\b|truncate\s+table\b|delete\s+from\s+[\w.\"']+\s*(;|$)|"
    r"alter\s+table\s+[\w.\"']+\s+drop\b)",
    re.I,
)

_EFFECT_RANK = {Effect.READ: 0, Effect.ADDITIVE: 1, Effect.MODIFY: 2, Effect.DESTROY: 3}


@dataclass(slots=True)
class SimpleCommand:
    name: str  # базовое имя исполняемого файла в нижнем регистре: /bin/rm → rm
    args: list[str]
    env: dict[str, str] = field(default_factory=dict)
    raw: str = ""
    inline_code: str | None = None  # код из python -c / node -e
    script_file: str | None = None  # файл сценария: bash x.sh, python x.py, psql -f x.sql
    unknown: bool = False  # содержимое недоступно классификации
    subcommands: list[SimpleCommand] = field(default_factory=list)  # вложенные: bash -c '…', $(…)
    stdin_fed: bool = False  # цели приходят из потока (xargs) — классификатору они не видны

    @property
    def normalized(self) -> str:
        return " ".join([self.name, *self.args])


@dataclass(slots=True)
class Verdict:
    effect: str
    level: int
    commands: list[str]
    unknown: bool
    notes: list[str]

    def to_dict(self) -> dict:
        return {
            "effect": self.effect,
            "effect_title": EFFECT_TITLES.get(self.effect, self.effect),
            "level": self.level,
            "commands": self.commands,
            "unknown": self.unknown,
            "notes": self.notes,
        }


# --- разбор -------------------------------------------------------------------------------------------------------------


def parse(command: str) -> list[SimpleCommand]:
    """Разобрать команду на простые команды: кавычки, ``&& || ; | &``, подстановки, обёртки, вложенные ``-c``."""
    out: list[SimpleCommand] = []
    for part in _split_top(command):
        if part.startswith(_MARK):
            op, _, target = part[1:].partition(" ")
            out.append(SimpleCommand(REDIRECT, [op, target], raw=part[1:]))
            continue
        simple = _simple(part)
        if simple is None:
            continue
        out.append(simple)
        out.extend(_nested(simple))
    return out


def _split_top(text: str) -> list[str]:
    """Разрезать по операторам верхнего уровня; скобки подстановок ``$( )`` и ``` `` ``` — тоже границы, их содержимое
    классифицируется как команды. Перенаправление потока — не команда: ``2>/dev/null`` и ``2>&1`` исчезают, а ``> файл``
    становится особой частью ``REDIRECT`` — записью в этот файл."""
    parts: list[str] = []
    buffer: list[str] = []

    def flush() -> None:
        part = "".join(buffer).strip()
        buffer.clear()
        if part:
            parts.append(part)

    quote: str | None = None
    depth_brace = 0
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if quote:
            buffer.append(ch)
            if ch == quote:
                quote = None
                if ch == "`":
                    flush()
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buffer.append(text[i : i + 2])
            i += 2
            continue
        if ch in "'\"":
            buffer.append(ch)
            quote = ch
            i += 1
            continue
        if ch == "`":
            flush()
            quote = ch
            i += 1
            continue
        if text.startswith("$((", i):  # арифметика: сравнения внутри — не перенаправления
            close = _close_paren(text, i + 1)
            buffer.append(text[i : close + 1])
            i = close + 1
            continue
        if text.startswith("$(", i):
            flush()
            i += 2
            continue
        if ch in "()":  # $(…), подъоболочка, подстановка процесса
            flush()
            i += 1
            continue
        if ch == "{":
            depth_brace += 1
            i += 1
            continue
        if ch == "}":
            depth_brace = max(0, depth_brace - 1)
            i += 1
            continue
        if depth_brace == 0 and (ch in "<>" or text.startswith("&>", i)):
            i = _redirect(text, i, buffer, parts)
            continue
        if depth_brace == 0 and _is_operator(text, i):
            flush()
            i += 2 if text.startswith("&&", i) or text.startswith("||", i) else 1
            continue
        buffer.append(ch)
        i += 1
    flush()
    return parts


def _is_operator(text: str, i: int) -> bool:
    return text[i] in ";|&\n" or text.startswith("&&", i) or text.startswith("||", i)


def _redirect(text: str, start: int, buffer: list[str], parts: list[str]) -> int:
    """Перенаправление с позиции ``start``; возвращает позицию после него. Номер потока (``2>``) уходит из команды,
    ``/dev/null`` и подобные цели ничего не меняют, heredoc пропускается до ограничителя."""
    i = start + (1 if text[start] == "&" else 0)
    op = text[i]
    i += 1
    while i < len(text) and text[i] in "<>|&-":
        op += text[i]
        i += 1
    op = op.lstrip("&")  # &>файл: оба потока в файл — как >
    kept = "".join(buffer)
    tail = kept.rsplit(None, 1)[-1] if kept.strip() else ""
    if op[0] == ">" and tail.isdigit() and start > 0 and not text[start - 1].isspace():
        buffer[:] = [kept[: len(kept) - len(tail)]]  # 2> — номер потока, не аргумент
    if "&" in op:
        return _word_end(text, i)  # 2>&1, <&0 — дублирование потоков, файла нет
    while i < len(text) and text[i] in " \t":
        i += 1
    if i < len(text) and text[i] == "(":  # >(команда), <(команда): скобка — граница, содержимое классифицируется как команда
        return i
    if op.startswith("<<") and not op.startswith("<<<"):
        end = _word_end(text, i)
        line_end = text.find("\n", end)
        if line_end < 0:
            return len(text)
        head = "".join(buffer).strip()  # команда до heredoc — первой, как в тексте
        buffer.clear()
        parts.extend(([head] if head else []) + _split_top(text[end:line_end]))  # остальное в строке с heredoc — команды и перенаправления
        return _heredoc_end(text, line_end + 1, text[i:end].strip("\"'"))
    end = _word_end(text, i)
    target = text[i:end]
    if op[0] == ">" and target and not target.startswith(NULL_DEVICES):
        parts.append(_MARK + (">>" if op.startswith(">>") else ">") + " " + target)
    return end


def _word_end(text: str, start: int) -> int:
    quote: str | None = None
    i = start
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == quote:
                quote = None
        elif ch == "\\" and i + 1 < len(text):
            i += 1
        elif ch in "'\"":
            quote = ch
        elif ch.isspace() or ch in ";|&<>()":
            break
        i += 1
    return i


def _close_paren(text: str, start: int) -> int:
    depth = 0
    quote: str | None = None
    for i in range(start, len(text)):
        ch = text[i]
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
    return len(text)


def _heredoc_end(text: str, position: int, delimiter: str) -> int:
    """Тело heredoc — данные, а не команды: пропустить до строки с ограничителем."""
    for line in text[position:].splitlines(keepends=True):
        position += len(line)
        if line.strip() == delimiter:
            break
    return position


_ESCAPABLE = set(" \"'`$&;|<>()\\*?[]~#=^{}!")


def _words(text: str) -> list[str]:
    words: list[str] = []
    token: list[str] = []
    quote: str | None = None
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if quote:
            if ch == quote:
                quote = None
            elif ch == "\\" and i + 1 < n and text[i + 1] in _ESCAPABLE and quote == '"':
                token.append(text[i + 1])
                i += 2
                continue
            else:
                token.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < n and text[i + 1] in _ESCAPABLE:
            token.append(text[i + 1])
            i += 2
            continue
        if ch in "'\"":
            quote = ch
            i += 1
            continue
        if ch.isspace():
            if token:
                words.append("".join(token))
                token = []
            i += 1
            continue
        token.append(ch)
        i += 1
    if token:
        words.append("".join(token))
    return words[:500]


def _simple(part: str) -> SimpleCommand | None:
    words = _words(part)
    env: dict[str, str] = {}
    while words and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]):
        key, _, value = words[0].partition("=")
        env[key] = value
        words = words[1:]
    if not words:
        return None
    name = _base(words[0])
    args = words[1:]
    if name in KEYWORDS:
        # if … then … fi, while … do … done, { …; }, ! cmd — ключевое слово отбрасываем, остальное разбираем
        return _simple(" ".join(words[1:]))

    # обёртки без содержимого: sudo rm …, nohup python …, env A=1 cmd
    if name == "command" and any(a in ("-v", "-V") for a in args):
        return SimpleCommand(name, [a for a in args if a not in ("-v", "-V")], env, part)  # command -v ищет имя, а не запускает его
    fed = False
    while name in WRAPPER_OPTIONS or name in ("nice", "timeout", "env", "xargs", "watch"):
        if name == "xargs":
            fed = True
        if name in ("env", "xargs"):
            while args and (re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", args[0]) or args[0].startswith("-")):
                args = args[1:]
        elif name == "timeout":
            args = args[1:]
        elif name == "nice":
            args = args[1:] if args and args[0].startswith("-") else args
        elif name == "watch":
            args = [a for a in args if not a.startswith("-")]
        else:
            while args and args[0].startswith("-"):
                args = args[1:]
        if not args:
            break
        name = _base(args[0])
        args = args[1:]
    return SimpleCommand(name, args, env, part, stdin_fed=fed)


def _base(word: str) -> str:
    name = word.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suffix in (".exe", ".cmd", ".bat"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    return name


def _nested(command: SimpleCommand) -> list[SimpleCommand]:
    """Вложенные команды: ``bash -c '…'``, ``pwsh -Command '…'``, ``python -c`` (код недоступен), ``psql -f``."""
    nested: list[SimpleCommand] = []
    flags = SHELL_WRAPPERS.get(command.name, ())
    if flags:
        index = next((i for i, a in enumerate(command.args) if a.lower() in flags), None)
        if index is not None and index + 1 < len(command.args):
            inner = " ".join(command.args[index + 1 :])
            nested.extend(parse(inner))
            command.args = command.args[:index]
    code_flags = INLINE_CODE.get(command.name, ())
    if code_flags:
        index = next((i for i, a in enumerate(command.args) if a in code_flags), None)
        if index is not None and index + 1 < len(command.args):
            command.inline_code = command.args[index + 1]
            command.unknown = True
            command.args = command.args[:index]
    if command.name == "psql":
        index = next((i for i, a in enumerate(command.args) if a in ("-f", "--file")), None)
        if index is not None and index + 1 < len(command.args):
            command.script_file = command.args[index + 1]
            command.unknown = True
    elif command.name not in SHELL_WRAPPERS and command.name not in INLINE_CODE:
        positional = [a for a in command.args if not a.startswith("-")]
        if positional and positional[0].lower().endswith(SCRIPT_SUFFIXES):
            command.script_file = positional[0]
            command.unknown = True
    return nested


# --- классификация -------------------------------------------------------------------------------------------------------


def classify(command: str, *, workspace: Path | None = None, read_file: Any = None) -> Verdict:
    """Эффект и уровень риска команды. ``read_file(path)`` открывает файл сценария классификатору (``psql -f``)."""
    commands = parse(command)
    if not commands:
        return Verdict(Effect.READ, RiskLevel.UNKNOWN, [], True, ["команда не разобрана"])
    effects: list[str] = []
    notes: list[str] = []
    unknown = False
    for simple in commands:
        effect, is_unknown, note = _effect_of(simple, workspace, read_file)
        effects.append(effect)
        unknown = unknown or is_unknown
        if note:
            notes.append(note)
    effect = max(effects, key=lambda e: _EFFECT_RANK.get(e, 2))
    if effect == Effect.DESTROY:
        level = RiskLevel.HIGH
    elif unknown:
        level = RiskLevel.UNKNOWN
    elif effect == Effect.READ:
        level = RiskLevel.LOW
    else:
        level = RiskLevel.MEDIUM
    return Verdict(effect, level, [s.name for s in commands if s.name != REDIRECT], unknown, notes)


def _effect_of(simple: SimpleCommand, workspace: Path | None, read_file: Any) -> tuple[str, bool, str | None]:
    if simple.name == REDIRECT:
        return _redirect_effect(simple.args[0], simple.args[1], workspace)
    if simple.script_file is not None:
        return _script_effect(simple, workspace, read_file)
    if simple.unknown and simple.inline_code is not None:
        return Effect.MODIFY, True, f"{simple.name}: код внутри аргумента классификатору недоступен"
    if simple.name == "find":
        if any(a in ("-delete",) for a in simple.args):
            return Effect.MODIFY, False, None
        if any(a in ("-exec", "-execdir", "-ok", "-okdir") for a in simple.args):
            # find … -exec rm … — классифицируем команду после -exec; цели, стоящие перед выражением, — корни поиска
            for flag in ("-exec", "-execdir", "-ok", "-okdir"):
                if flag in simple.args:
                    tail = simple.args[simple.args.index(flag) + 1 :]
                    placeholder = "{}" in tail
                    tail = [a for a in tail if a not in ("{}", "\\;", ";", "+")]
                    if not tail:
                        return Effect.READ, False, None
                    inner = SimpleCommand(_base(tail[0]), tail[1:], raw=" ".join(tail))
                    effect, is_unknown, note = _effect_of(inner, workspace, read_file)
                    if effect == Effect.MODIFY and inner.name in DELETING and not [a for a in inner.args if not a.startswith("-")]:
                        roots = [a for a in simple.args[: simple.args.index(flag)] if not a.startswith("-") and a not in ("(", ")")][:1] or ["."]
                        return _delete_effect(SimpleCommand(inner.name, [*inner.args, *roots], raw=inner.raw, stdin_fed=placeholder), workspace)
                    return effect, is_unknown, note
        if any(a.startswith("-o") or a == "-f" for a in simple.args if a in ("-ok", "-fprintf")):
            return Effect.ADDITIVE, False, None
        return Effect.READ, False, None
    if simple.name in ("sed", "awk", "gawk") and any(a == "-i" or a.startswith("-i") for a in simple.args if simple.name == "sed"):
        return Effect.MODIFY, False, None
    if simple.name in SHELL_WRAPPERS:
        return Effect.READ, False, None  # сама обёртка ничего не делает; эффект несут вложенные команды
    if simple.name == "git":
        return _git_effect(simple), False, None
    if simple.name in ("psql", "mysql", "redis-cli", "sqlite3"):
        text = " ".join(simple.args)
        if DESTRUCTIVE_SQL.search(text):
            return Effect.DESTROY, False, "деструктивный SQL в аргументах"
        return Effect.MODIFY, False, None
    if simple.name in DELETING:
        return _delete_effect(simple, workspace)
    if simple.name in READ_ONLY:
        return Effect.READ, False, None
    if simple.name in ADDITIVE:
        return Effect.ADDITIVE, False, None
    if simple.name in MODIFYING:
        return Effect.MODIFY, False, None
    return Effect.MODIFY, True, f"неизвестная команда {simple.name}"


def _redirect_effect(op: str, target: str, workspace: Path | None) -> tuple[str, bool, str | None]:
    """Запись через ``>``/``>>``: в рабочей области и во временном пространстве — изменение (откат по снимку хода)
    или добавление; вне их перезапись чужого файла — всегда человек."""
    if ".." in Path(target).parts or _outside(target, workspace):
        return Effect.DESTROY, False, "запись через перенаправление вне рабочей области"
    return (Effect.ADDITIVE if op == ">>" else Effect.MODIFY), False, None


_WINDOWS_DRIVE = re.compile(r"^([A-Za-z]:)[\\/](.*)$", re.S)
_WSL_DRIVE = re.compile(r"/mnt/([a-z])(/.*)?")


def _outside(target: str, workspace: Path | None) -> bool:
    if workspace is None or target.startswith(TEMP_ROOTS):
        return False
    if not (target.startswith(("/", "\\")) or _WINDOWS_DRIVE.match(target)):
        return False
    root = Path(workspace).resolve()
    return _within(_locate(target, root), root) is None


def _locate(target: str, root: Path) -> Path:
    """Цель как путь, сравнимый с корнем рабочей области: относительный — от корня; путь в записи Windows
    (``C:\\…``, ``\\\\сервер\\ресурс``) остаётся собой на любом хосте — на Linux он не «относительный»; путь в записи
    дистрибутива WSL (``/mnt/c/…``) — тот же диск, что и рабочая область."""
    drive = _WINDOWS_DRIVE.match(target)
    if drive:
        return Path(f"{drive.group(1).upper()}/{drive.group(2).replace(chr(92), '/')}")
    if target.startswith(("\\\\", "//")):
        return Path("//" + target.lstrip("\\/").replace("\\", "/"))
    mounted = _WSL_DRIVE.fullmatch(target)
    if mounted and root.drive:  # путь в записи дистрибутива WSL к тому же диску, что и рабочая область
        return Path(f"{mounted.group(1).upper()}:{mounted.group(2) or '/'}")
    candidate = Path(target)
    return candidate if candidate.is_absolute() else root / candidate


def _within(candidate: Path, root: Path) -> Path | None:
    """Цель внутри рабочей области — её разрешённый путь; вне её (в том числе чужой диск или сетевой ресурс) — ``None``.
    Сетевой путь не разрешается: сравнение по тексту, без обращения к серверу ради классификации команды."""
    text = candidate.as_posix()
    if text.startswith("//"):
        base = root.as_posix().rstrip("/").lower()
        return candidate if text.lower() == base or text.lower().startswith(base + "/") else None
    if not candidate.is_absolute():  # путь в записи чужой системы (``C:/…`` на Linux) внутри рабочей области не бывает
        return None
    resolved = candidate.resolve()
    try:
        resolved.relative_to(root)
    except ValueError:
        return None
    return resolved


def _script_effect(simple: SimpleCommand, workspace: Path | None, read_file: Any) -> tuple[str, bool, str | None]:
    """Файл сценария: содержимое доступно — классифицируем его; недоступно — неизвестно (спросить)."""
    content = None
    if read_file is not None:
        try:
            content = read_file(simple.script_file)
        except Exception:  # noqa: BLE001 - любой сбой чтения = «не видно»
            content = None
    if content is None:
        return Effect.MODIFY, True, f"файл сценария {simple.script_file} классификатору недоступен"
    if simple.name == "psql" or simple.script_file.lower().endswith((".sql",)):
        if DESTRUCTIVE_SQL.search(content):
            return Effect.DESTROY, False, f"в {simple.script_file} найдено деструктивное выражение"
        return Effect.MODIFY, False, None
    if simple.script_file.lower().endswith((".sh", ".bash", ".zsh", "")) or simple.name in ("bash", "sh", "zsh"):
        verdict = classify(content, workspace=workspace, read_file=read_file)
        return verdict.effect, verdict.unknown, None
    if simple.script_file.lower().endswith(".ps1") or simple.name in ("pwsh", "powershell"):
        verdict = classify_pwsh(content, workspace=workspace, read_file=read_file)
        return verdict.effect, verdict.unknown, None
    return Effect.MODIFY, False, None  # произвольный код внутри песочницы


def _delete_effect(simple: SimpleCommand, workspace: Path | None) -> tuple[str, bool, str | None]:
    """Удаление: вне рабочей области или с выходом за её пределы — ``destroy``; внутри — ``modify`` (откат по снимку)."""
    targets = [a for a in simple.args if not a.startswith("-")]
    flags = [a.lower() for a in simple.args if a.startswith("-")]
    recursive = any(f in ("-r", "-rf", "-fr", "-rv", "-fo", "-recurse", "-force") or f.startswith(("--recursive", "-r")) for f in flags)
    if not targets:
        if simple.stdin_fed:
            return Effect.DESTROY, False, "цели удаления приходят из потока (xargs) — классификатору они не видны"
        return Effect.MODIFY, False, None
    if any(t in ("{}", "./*", "*") for t in targets):
        return Effect.DESTROY, False, "цели удаления приходят из потока или заданы шаблоном"
    if workspace is None:
        return Effect.DESTROY if recursive else Effect.MODIFY, False, None
    root = Path(workspace).resolve()
    for target in targets:
        # find . … -exec rm {} : удаляются только найденные файлы, а не сама рабочая область (без -r)
        partial = simple.stdin_fed and target == "." and not recursive
        if target in (".", "/", "~", "./*", "~/*") and not partial:
            return Effect.DESTROY, False, "цель удаления — дом или вся рабочая область"
        if ".." in Path(target).parts:
            return Effect.DESTROY, False, "цель удаления выходит за пределы рабочей области"
        if "$" in target or target.startswith("%") or target.startswith("~"):
            return Effect.DESTROY, False, "цель удаления задана переменной окружения — классификатору она не видна"
        located = _locate(target, root)
        resolved = _within(located, root)
        if resolved is None:
            return Effect.DESTROY, False, "цель удаления вне рабочей области"
        if resolved == root and not partial:
            return Effect.DESTROY, False, "цель удаления — корень рабочей области"
    return Effect.MODIFY, False, None


def _git_effect(simple: SimpleCommand) -> str:
    args = [a for a in simple.args if not a.startswith("-")]
    flags = [a.lower() for a in simple.args if a.startswith("-")]
    sub = args[0] if args else ""
    if sub == "push":
        if any(f in ("-f", "--force", "--mirror", "--delete", "-d") or f.startswith("--force") for f in flags) or any(a.startswith("+") or a.startswith("--delete") for a in simple.args):
            return Effect.DESTROY
        return Effect.ADDITIVE
    if sub in ("filter-branch", "filter-repo"):
        return Effect.DESTROY
    if sub in ("reset", "checkout", "restore", "clean", "switch", "rebase") and any(
        f in ("-hard", "-fd", "-fdx", "-dfx", "-f", "-x", "-ff") or f.startswith("--hard") for f in flags
    ):
        return Effect.MODIFY
    if sub in ("status", "log", "diff", "show", "rev-parse", "ls-files", "describe", "blame", "shortlog", "ls-remote", "grep", "ls-tree", "cat-file", "help", "version"):
        return Effect.READ
    if sub in ("branch", "tag") and not any(f in ("-d", "-d", "-D", "--delete") for f in flags):
        return Effect.READ
    if sub == "config" and len(args) < 3:
        return Effect.READ
    if sub == "remote" and len(args) < 2:
        return Effect.READ
    if sub == "stash" and len(args) >= 2 and args[1] in ("drop", "clear"):
        return Effect.MODIFY
    return Effect.MODIFY if sub else Effect.READ


def classify_pwsh(script: str, *, workspace: Path | None = None, read_file: Any = None) -> Verdict:
    """Строка PowerShell: операторы ``;`` и ``|``; псевдонимы ``rm/del/ri`` → ``Remove-Item``."""
    statements: list[str] = []
    current: list[str] = []
    quote: str | None = None
    for ch in script:
        if quote:
            if ch == quote:
                quote = None
            current.append(ch)
        elif ch in "'\"":
            quote = ch
            current.append(ch)
        elif ch in ";|":
            statements.append("".join(current))
            current = []
        else:
            current.append(ch)
    statements.append("".join(current))
    verdicts = [classify(s.strip(), workspace=workspace, read_file=read_file) for s in statements if s.strip()]
    if not verdicts:
        return Verdict(Effect.READ, RiskLevel.UNKNOWN, [], True, ["пустой сценарий"])
    return Verdict(
        max((v.effect for v in verdicts), key=lambda e: _EFFECT_RANK[e]),
        max(v.level for v in verdicts),
        [n for v in verdicts for n in v.commands],
        any(v.unknown for v in verdicts),
        [n for v in verdicts for n in v.notes],
    )


# --- сопоставление с шаблоном правила -----------------------------------------------------------------------------------


def match_command(pattern: str, command: str) -> bool:
    """Шаблон правила (``git push*``, ``/bin/rm``) матчится с каждой простой командой и с текстом целиком.

    ``/bin/rm`` и ``rm`` — одно и то же правило: базовое имя, поэтому ``/bin/rm`` не обходит запрет ``rm *``.
    """
    pattern = pattern.strip()
    regex = re.compile("(?:" + translate_glob(pattern) + ")$")

    def hit(text: str) -> bool:
        return bool(regex.match(text)) or fnmatch.fnmatchcase(text, pattern)

    if hit(command.strip()):
        return True
    for simple in parse(command):
        base = os.path.basename(pattern)
        if hit(simple.normalized) or hit(simple.name) or fnmatch.fnmatchcase(simple.name, base):
            return True
    return False


def simple_commands(command: str) -> list[str]:
    return [s.normalized for s in parse(command)]
