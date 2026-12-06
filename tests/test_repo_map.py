"""Карта репозитория (FR-CORE-024): символы из tree-sitter (Python, Go, C#, C++), ссылки по именам, ранжирование по
использованию, кэш по состоянию дерева; инструменты агента — карта, структура файла, «кто использует»."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from chebubryator3000.core.agent import RunRequest
from chebubryator3000.core.config import CoreConfig
from chebubryator3000.core.container import CoreServices
from chebubryator3000.core.events import Actor
from chebubryator3000.core.gateway import ModelCatalog
from chebubryator3000.core.gateway import mock as gw
from chebubryator3000.core.repo_map import build_map
from chebubryator3000.core.sandbox import LocalRuntime
from chebubryator3000.core.tools.base import ToolContext
from tests.support import async_test, write
from tests.test_gateway import CATALOG
from tests.test_loop import OWNER, finish

pytest.importorskip("tree_sitter")
pytest.importorskip("tree_sitter_python")

AGENT = Actor("agent", "pr_main", "chebubryator3000")

MODELS = '''"""Модели заказа."""

DISCOUNT = 0.1


class Order:
    """Заказ покупателя."""

    def __init__(self, items):
        self.items = list(items)

    def total(self):
        """Сумма с учётом скидки."""
        return sum(self.items) * (1 - DISCOUNT)

    def lines(self):
        return len(self.items)


async def load(order_id):
    return Order([])
'''

SERVICE = '''from models import Order, DISCOUNT


def place(items):
    order = Order(items)
    return Order.total(order), order.lines(), DISCOUNT
'''

CLI = '''from service import place
from models import Order

print(place([1, 2]), Order)
'''


def sample(root: Path) -> Path:
    write(root / ".venv" / "junk.py", "def poison():\n    return 1\n")
    write(root / "models.py", MODELS)
    write(root / "service.py", SERVICE)
    write(root / "cli.py", CLI)
    write(root / "notes.md", "# не код\n")
    return root


# --- карта ---------------------------------------------------------------------------------------------------------------


def test_symbols_references_and_ranking_come_from_the_source_tree(tmp_path):
    root = sample(tmp_path / "app")
    repo = build_map(root)
    assert repo.files == 3 and repo.to_dict()["symbol_count"] == 7 and "poison" not in repo.definitions  # .venv и не-код пропущены
    order = repo.definitions["Order"][0]
    assert order.kind == "class" and order.path == "models.py" and order.line == 6 and order.end_line == 17 and order.doc == "Заказ покупателя."
    total = repo.definitions["total"][0]
    assert total.qualified == "Order.total" and total.kind == "method" and total.parent == "Order" and total.doc == "Сумма с учётом скидки."
    assert repo.definitions["__init__"][0].doc == ""  # не docstring
    assert repo.definitions["DISCOUNT"][0].kind == "constant" and repo.definitions["DISCOUNT"][0].line == 3  # присваивание на уровне модуля — константа
    top = repo.find("", limit=4)
    assert [row["qualified"] for row in top] == ["Order", "DISCOUNT", "Order.total", "Order.__init__"] and [row["refs"] for row in top] == [3, 2, 2, 1]  # метод: уточнённые употребления + половина популярности класса
    assert repo.callers("place") == {"name": "place", "definitions": [repo.definitions["place"][0].to_dict()], "referenced_in": ["cli.py"]}
    assert [symbol.qualified for symbol in repo.outline("service.py")] == ["place"] and [symbol.qualified for symbol in repo.outline("app/models.py")] == ["DISCOUNT", "Order", "Order.__init__", "Order.total", "Order.lines", "load"]
    assert [row["name"] for row in repo.find("loa", kind="function")] == ["load"] and [row["name"] for row in repo.find("zzz")] == []
    assert build_map(root) is repo  # дерево не менялось — карта из кэша
    write(root / "cli.py", CLI + "\n")
    rebuilt = build_map(root)
    assert rebuilt is not repo and rebuilt.files == 3 and rebuilt.symbols  # файл изменился — карта перестроена


@pytest.mark.parametrize(
    ("suffix", "source", "expected"),
    [
        ("main.go", 'package main\n\ntype Server struct{}\n\nfunc (s *Server) Stop() error { return nil }\n\nfunc Listen() (*Server, error) { return &Server{}, nil }\n', [("Server", "type"), ("Stop", "method"), ("Listen", "function")]),
        ("Program.cs", "namespace App;\n\npublic record Point(int X, int Y);\n\npublic class Widget\n{\n    public int Count { get; set; }\n    public void Draw() {}\n}\n\npublic interface IDraw { void Draw(); }\n", [("Point", "class"), ("Widget", "class"), ("Draw", "method"), ("IDraw", "class"), ("Draw", "method")]),
        ("calc.cpp", "#define LIMIT 10\n\nstruct Point { int x; };\n\nint add(int a, int b) { return a + b; }\n\nPoint *make() { return new Point{}; }\n\nPoint Point::mirror() { return *this; }\n", [("LIMIT", "macro"), ("Point", "class"), ("add", "function"), ("make", "function"), ("mirror", "function")]),
    ("notes.rs", "fn main() {}", []),
    ("data.txt", "name = 1", []),
    ],
)
def test_other_languages_are_read_by_their_grammars_and_unknown_ones_skipped(tmp_path: Path, suffix: str, source: str, expected: list[tuple[str, str]]):
    pytest.importorskip("tree_sitter_go")
    pytest.importorskip("tree_sitter_cpp")
    pytest.importorskip("tree_sitter_c_sharp")
    path = tmp_path / suffix
    write(path, source)
    repo = build_map(tmp_path)
    assert [(symbol.name, symbol.kind) for symbol in repo.symbols] == expected and repo.files == (0 if not expected else 1)


def test_without_tree_sitter_the_map_is_simply_empty(tmp_path, monkeypatch: pytest.MonkeyPatch):
    import chebubryator3000.core.repo_map as module

    root = sample(tmp_path / "app")
    monkeypatch.setattr(module, "_language", lambda suffix: None)
    assert build_map(root).symbols == [] and build_map(root).files == 0


# --- инструменты ---------------------------------------------------------------------------------------------------------


@async_test
async def test_agent_tools_navigate_the_repository_and_the_output_is_untrusted(isolated_home, workdir):
    root = sample(workdir)
    server = gw.MockGateway(embed_dim=32)
    url = await server.start()
    server.enqueue(gw.tool_calls(("tool_search", {"query": "repo map"})), gw.tool_calls(("repo_map", {"query": "ord"}), ("repo_outline", {"path": "models.py"}), ("repo_callers", {"name": "place"})), gw.text("Нашёл: Order в models.py"))
    core = CoreServices.create(CoreConfig.from_dict({"gateway": {"url": url, "autostart": False, "retries": 0, "backoff_s": 0.0, "timeout_s": 30.0}}, home=isolated_home), runtime=LocalRuntime(), catalog=ModelCatalog.from_dict(CATALOG))
    try:
        session = core.sessions.create(cwd=str(root), interface="cli", title="Код")
        ctx = ToolContext(run_id="", session_id=session.id, task_id=None, cwd=root, actor=AGENT, services=core, interface="cli")
        found = await core.registry.execute("repo_map", {"query": "ord"}, ctx)
        assert found.ok and "Order — models.py:6  Заказ покупателя." in found.output and '<untrusted-content source="repo">' in found.output  # код проекта — недоверенный контент
        assert found.data["symbols"][0]["qualified"] == "Order" and [row["qualified"] for row in found.data["symbols"]] == ["Order", "Order.total", "Order.__init__", "Order.lines"] and found.data["files"] == 3 and found.data["symbol_count"] == 7
        outline = await core.registry.execute("repo_outline", {"path": "models.py"}, ctx)
        assert outline.ok and "constant DISCOUNT" in outline.output and "class    Order" in outline.output and "method   total" in outline.output  # построчно, методы — с отступом под классом
        assert [symbol["qualified"] for symbol in outline.data["symbols"]] == ["DISCOUNT", "Order", "Order.__init__", "Order.total", "Order.lines", "load"]
        used = await core.registry.execute("repo_callers", {"name": "place"}, ctx)
        assert used.ok and "Употреблено в: cli.py" in used.output
        missing = await core.registry.execute("repo_callers", {"name": "нет-такого"}, ctx)
        assert not missing.ok and missing.error["code"] == "repo.unknown"

        result = await core.loop.run(RunRequest(session_id=session.id, text="Что здесь есть?", actor=OWNER, interface="cli", workspace_root=root))
        assert result.ok and result.text == "Нашёл: Order в models.py"
        assert "repo_map" in str([event.payload for event in core.events.list(session.id, types=("tool_result",))][0]["text"])  # отложенные схемы: инструмент найден через tool_search (FR-EXT-007)
    finally:
        await finish(core, server)
