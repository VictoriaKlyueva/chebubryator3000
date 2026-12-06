"""Карта репозитория (FR-CORE-024): символы → граф ссылок → ранжирование — навигация по коду без embeddings.

Символы извлекаются tree-sitter (Python, Go, C/C++, C#; без грамматики язык просто пропускается). Ссылки — по именам
определённых символов в файлах проекта (кто каким именем пользуется). Ранжирование — по числу файлов, ссылающихся на
символ: чаще всего используемые определения оказываются первыми. Карта строится один раз на состояние дерева и
перестраивается, когда файлы изменились; большие и явно чужие каталоги (``.git``, ``.venv``, ``node_modules``…)
пропускаются. Ссылки считаются по именам, без разрешения типов: карта — навигация, а не статический анализ.
"""

from __future__ import annotations

import bisect
import importlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chebubryator3000.core.jsonutil import stable_hash

SKIP_DIRS = frozenset({".git", ".hg", ".svn", ".venv", "venv", "env", "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", ".chebubryator3000", "build", "dist", "target", ".idea", ".vscode", "site-packages"})
MAX_FILES = 5000
MAX_FILE_BYTES = 1_000_000
MAX_SYMBOLS = 50_000
WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
DOTTED = re.compile(r"\b([A-Za-z_]\w*)\.([A-Za-z_]\w*)")
CACHE_SIZE = 4
PYTHON = ("function_definition", "class_definition")
GO = ("function_declaration", "method_declaration", "type_spec")
CSHARP = ("class_declaration", "interface_declaration", "struct_declaration", "record_declaration", "enum_declaration", "method_declaration", "constructor_declaration", "delegate_declaration")
CPP_NAMED = ("struct_specifier", "class_specifier", "enum_specifier", "union_specifier", "preproc_def", "preproc_function_def", "type_definition", "alias_declaration")
WRAP_INNER = ("function_declarator", "parenthesized_declarator", "pointer_declarator", "reference_declarator", "array_declarator", "qualified_identifier")


@dataclass(slots=True)
class Symbol:
    name: str
    kind: str
    path: str
    line: int
    end_line: int
    parent: str = ""
    doc: str = ""

    @property
    def qualified(self) -> str:
        return f"{self.parent}.{self.name}" if self.parent and self.parent != self.name else self.name

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "qualified": self.qualified, "kind": self.kind, "path": self.path, "line": self.line, "end_line": self.end_line, "parent": self.parent, "doc": self.doc}


@dataclass(slots=True)
class RepoMap:
    root: Path
    symbols: list[Symbol] = field(default_factory=list)
    definitions: dict[str, list[Symbol]] = field(default_factory=dict)  # имя → где определено
    references: dict[str, set[str]] = field(default_factory=dict)  # имя → файлы, где имя употреблено вне строки определения
    files: int = 0
    skipped: list[str] = field(default_factory=list)  # языки без грамматики

    def rank(self, symbol: Symbol) -> int:
        """Сколько файлов используют символ. Член класса считается по уточнённым употреблениям (``Order.total``)
        плюс половина популярности класса: метод нужного класса заметен, но не заслоняет сам класс, и всякие
        ``get`` и ``run`` не вытесняют всё остальное."""
        if symbol.parent:
            return len(self.references.get(symbol.qualified, ())) + len(self.references.get(symbol.parent, ())) // 2
        return len(self.references.get(symbol.name, ()))

    def find(self, query: str = "", *, limit: int = 30, kind: str = "") -> list[dict[str, Any]]:
        """Символы по подстроке имени (пусто — все), сначала используемые; внутри одного веса — по алфавиту."""
        needle = query.strip().lower()
        found = [(self.rank(symbol), symbol) for symbol in self.symbols if (not needle or needle in symbol.name.lower() or needle in symbol.qualified.lower()) and (not kind or symbol.kind == kind)]
        found.sort(key=lambda item: (-item[0], item[1].qualified, item[1].path, item[1].line))
        return [{**symbol.to_dict(), "refs": rank} for rank, symbol in found[:limit]]

    def outline(self, path: str) -> list[Symbol]:
        """Символы одного файла по порядку; вложенные (методы) — с именем класса. Путь — от корня проекта или длиннее."""
        wanted = path.replace("\\", "/").lstrip("./")
        return [symbol for symbol in self.symbols if symbol.path == wanted or symbol.path.endswith("/" + wanted) or wanted.endswith("/" + symbol.path)]

    def callers(self, name: str) -> dict[str, Any]:
        """Определения имени и файлы, где оно употреблено (для метода — и уточнённые ``Класс.метод`` употребления)."""
        definitions = self.definitions.get(name, [])
        files: set[str] = set(self.references.get(name, ()))
        for symbol in definitions:
            files.update(self.references.get(symbol.qualified, ()))
        return {"name": name, "definitions": [symbol.to_dict() for symbol in definitions], "referenced_in": sorted(files)}

    def graph(self, limit: int = 50) -> list[dict[str, Any]]:
        """Наиболее используемые символы — вершины графа ссылок по числу входящих рёбер."""
        return self.find("", limit=limit)

    def to_dict(self) -> dict[str, Any]:
        return {"root": str(self.root), "files": self.files, "symbol_count": len(self.symbols)}


# --- грамматики ------------------------------------------------------------------------------------------------------------

_LANGUAGES: dict[str, tuple[str, Any]] | None = None


def _language(suffix: str) -> tuple[str, Any] | None:
    """``(язык, Language)`` по расширению; грамматика не установлена — ``None`` (язык пропускается)."""
    global _LANGUAGES
    if _LANGUAGES is None:
        found: dict[str, tuple[str, Any]] = {}
        try:
            import tree_sitter
            import tree_sitter_python

            found[".py"] = ("python", tree_sitter.Language(tree_sitter_python.language()))
            for suffix, module in ((".go", "tree_sitter_go"), (".c", "tree_sitter_cpp"), (".h", "tree_sitter_cpp"), (".cpp", "tree_sitter_cpp"), (".cc", "tree_sitter_cpp"), (".hpp", "tree_sitter_cpp"), (".cs", "tree_sitter_c_sharp")):
                try:
                    grammar = importlib.import_module(module)
                    found[suffix] = ("go" if suffix == ".go" else "csharp" if suffix == ".cs" else "cpp", tree_sitter.Language(grammar.language()))
                except ImportError:
                    continue
        except ImportError:
            found = {}
        _LANGUAGES = found
    return _LANGUAGES.get(suffix)


def _parser(suffix: str) -> Any:
    try:
        import tree_sitter
    except ImportError:  # pragma: no cover - без tree-sitter карта просто пуста
        return None
    language = _language(suffix)
    return tree_sitter.Parser(language[1]) if language else None


def _text(node: Any) -> str:
    return (node.text or b"").decode("utf-8", errors="replace")


def _name_of(node: Any, lang: str) -> str | None:
    """Имя определения по типу узла: у большинства — поле ``name``; в C/C++ функция названа в деклараторе."""
    kind = node.type
    if lang == "python":
        wanted = kind in PYTHON
    elif lang == "go":
        wanted = kind in GO
    elif lang == "csharp":
        wanted = kind in CSHARP
    else:
        if kind == "function_definition":
            declarator = node.child_by_field_name("declarator")
            for _ in range(6):
                if declarator is None:
                    return None
                if declarator.type == "identifier":
                    return _text(declarator)
                if declarator.type == "qualified_identifier":
                    return _text(declarator).rsplit("::", 1)[-1]
                if declarator.type not in WRAP_INNER:
                    break
                declarator = declarator.child_by_field_name("declarator")
            return None
        wanted = kind in CPP_NAMED
    if not wanted:
        return None
    named = node.child_by_field_name("name")
    return _text(named) if named is not None else None


def _kind(node: Any, lang: str, parent: str) -> str:
    kind = node.type
    if kind in ("function_definition", "function_declaration", "method_declaration", "method_definition"):
        return "method" if parent or kind.startswith("method") else "function"
    if "class" in kind or "struct" in kind or "interface" in kind or "record" in kind:
        return "class"
    if "enum" in kind:
        return "enum"
    if kind in ("type_spec", "type_definition", "alias_declaration"):
        return "type"
    if kind.startswith("preproc"):
        return "macro"
    if "constructor" in kind or "delegate" in kind:
        return "method"
    return kind.replace("_", " ")


def _doc(node: Any) -> str:
    """Первая строка docstring (Python): первое выражение тела — строковый литерал, а не присваивание."""
    body = node.child_by_field_name("body")
    if body is None or not body.children:
        return ""
    statement = next((child for child in body.children if child.is_named), None)
    if statement is None or statement.type != "expression_statement" or not statement.children or statement.children[0].type != "string":
        return ""
    text = _text(statement.children[0]).strip().strip("\"'")
    return text.splitlines()[0][:120] if text else ""


def symbols_of(source: bytes, path: str, lang: str, parser: Any) -> list[Symbol]:
    """Определения одного файла: обход именованных узлов, с вложенностью (метод — внутри класса). В Python на уровне
    модуля определением считается и присваивание простому имени — константа."""

    def constant(child: Any) -> str | None:
        if lang != "python" or child.type != "expression_statement" or not child.children or child.children[0].type != "assignment":
            return None
        left = child.children[0].child_by_field_name("left")
        return _text(left) if left is not None and left.type == "identifier" else None

    found: list[Symbol] = []

    def walk(node: Any, parents: tuple[str, ...]) -> None:
        for child in node.children:
            if not child.is_named:
                continue
            name = _name_of(child, lang)
            if not parents and not name and (constant_name := constant(child)):
                found.append(Symbol(constant_name, "constant", path, child.start_point[0] + 1, child.end_point[0] + 1))
                continue
            if name:
                parent = parents[-1] if parents else ""
                found.append(Symbol(name, _kind(child, lang, parent), path, child.start_point[0] + 1, child.end_point[0] + 1, parent, _doc(child) if lang == "python" else ""))
                walk(child, (*parents, name))
            else:
                walk(child, parents)

    walk(parser.parse(source).root_node, ())
    return found


# --- построение ------------------------------------------------------------------------------------------------------------

_CACHE: dict[str, tuple[str, RepoMap]] = {}


def files_of(root: Path) -> list[tuple[str, Path, float, int]]:
    """Исходники проекта — с временем и размером (это и есть подпись состояния дерева для кэша)."""
    found: list[tuple[str, Path, float, int]] = []
    for directory, subdirs, names in os.walk(root):
        subdirs[:] = sorted(name for name in subdirs if name not in SKIP_DIRS and not name.startswith("."))
        for name in sorted(names):
            suffix = name[name.rindex(".") :] if "." in name else ""
            if _language(suffix) is None:
                continue
            path = Path(directory) / name
            try:
                stat = path.stat()
            except OSError:
                continue
            if stat.st_size > MAX_FILE_BYTES:
                continue
            found.append((path.relative_to(root).as_posix(), path, stat.st_mtime, stat.st_size))
            if len(found) >= MAX_FILES:
                return found
    return found


def build_map(root: Path | str) -> RepoMap:
    """Карта репозитория: по кэшу, пока дерево не изменилось."""
    root = Path(root).resolve()
    files = files_of(root)
    signature = stable_hash([(rel, mtime, size) for rel, _path, mtime, size in files], length=16)
    cached = _CACHE.get(str(root))
    if cached is not None and cached[0] == signature:
        return cached[1]
    repo = RepoMap(root)
    texts: dict[str, str] = {}
    lines: dict[str, list[int]] = {}
    parsers: dict[str, Any] = {}
    for rel, path, _mtime, _size in files:
        suffix = "." + rel.rsplit(".", 1)[-1]
        lang = _language(suffix)
        if lang is None:
            continue
        if suffix not in parsers:
            parsers[suffix] = _parser(suffix)
        parser = parsers[suffix]
        if parser is None:
            continue
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        repo.files += 1
        repo.symbols.extend(symbols_of(raw, rel, lang[0], parser))
        if len(repo.symbols) > MAX_SYMBOLS:
            repo.symbols = repo.symbols[:MAX_SYMBOLS]
            break
        texts[rel] = raw.decode("utf-8", errors="replace")
        lines[rel] = [0] + [match.end() for match in re.finditer("\n", texts[rel])]  # начала строк: смещение → номер строки
    for symbol in repo.symbols:
        repo.definitions.setdefault(symbol.name, []).append(symbol)
    defined = set(repo.definitions)
    qualified_names = {symbol.qualified for symbol in repo.symbols if symbol.parent}
    definition_lines: dict[tuple[str, str], set[int]] = {}
    for symbol in repo.symbols:
        definition_lines.setdefault((symbol.path, symbol.name), set()).update(range(symbol.line, symbol.end_line + 1))
    for rel, text in texts.items():
        starts = lines[rel]
        for match in WORD.finditer(text):
            word = match.group(0)
            if word not in defined:
                continue
            line = bisect.bisect_right(starts, match.start()) + 1
            if line in definition_lines.get((rel, word), ()):
                continue
            repo.references.setdefault(word, set()).add(rel)
        for match in DOTTED.finditer(text):  # уточнённые употребления: Order.total, Service.run
            key = f"{match.group(1)}.{match.group(2)}"
            if key in qualified_names:
                repo.references.setdefault(key, set()).add(rel)
    if len(_CACHE) >= CACHE_SIZE:
        _CACHE.clear()
    _CACHE[str(root)] = (signature, repo)
    return repo


__all__ = ["MAX_FILES", "SKIP_DIRS", "RepoMap", "Symbol", "build_map", "files_of", "symbols_of"]
