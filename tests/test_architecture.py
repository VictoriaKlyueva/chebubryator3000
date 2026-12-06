"""Архитектурные запреты (FR-LLM-007, NFR-002, NFR-013): в коде нет клиентов API провайдеров и агентных фреймворков —
модель доступна только через шлюз; песочница по умолчанию без сети, allowlist — только через настроенный прокси."""

from __future__ import annotations

import ast
import tomllib
from pathlib import Path

import pytest

from chebubryator3000.core.sandbox.runtimes import ContainerRuntime, ExecSpec

ROOT = Path(__file__).resolve().parents[1]

# SDK провайдеров и агентные фреймворки: импорт в любом модуле «chebubryator3000» запрещён (ADR-0012, ADR-0014).
BANNED_IMPORTS = frozenset(
    {
        "openai",
        "anthropic",
        "google",
        "genai",
        "vertexai",
        "boto3",
        "azure",
        "ollama",
        "mistralai",
        "cohere",
        "groq",
        "together",
        "litellm",
        "langchain",
        "langchain_core",
        "langgraph",
        "langsmith",
        "crewai",
        "autogen",
        "ag2",
        "pydantic_ai",
        "llama_index",
        "haystack",
        "semantic_kernel",
        "dspy",
        "smolagents",
    }
)
BANNED_DISTRIBUTIONS = frozenset(
    {
        "openai",
        "anthropic",
        "google-generativeai",
        "boto3",
        "ollama",
        "mistralai",
        "cohere",
        "groq",
        "together",
        "langchain",
        "langchain-core",
        "langgraph",
        "langsmith",
        "crewai",
        "pyautogen",
        "autogen",
        "pydantic-ai",
        "llama-index",
        "llama-index-core",
        "haystack-ai",
        "semantic-kernel",
        "dspy",
        "smolagents",
    }
)
# Протокол моделей и адреса провайдеров знает только пакет шлюза; остальное ядро зовёт GatewayClient.
PROVIDER_MARKERS = ("/chat/completions", "/v1/embeddings", "/v1/messages", "api.openai.com", "api.anthropic.com", "generativelanguage.googleapis.com")


def sources() -> list[Path]:
    return sorted(path for path in (ROOT / "chebubryator3000").rglob("*.py") if "__pycache__" not in path.parts)


def imports_of(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), str(path))):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module.split(".")[0])
    return names


def distribution(requirement: str) -> str:
    return requirement.split(";")[0].split("[")[0].split("<")[0].split(">")[0].split("=")[0].split("!")[0].split("~")[0].strip().lower().replace("_", "-")


def test_no_provider_clients_or_agent_frameworks_are_imported():
    offenders = {path.relative_to(ROOT).as_posix(): sorted(imports_of(path) & BANNED_IMPORTS) for path in sources()}
    offenders = {path: names for path, names in offenders.items() if names}
    assert offenders == {}, f"Прямой клиент провайдера или агентный фреймворк там, где им нельзя: {offenders}"


def test_declared_dependencies_carry_no_banned_distributions():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    declared = [distribution(requirement) for requirement in project["dependencies"]]
    for extra in project.get("optional-dependencies", {}).values():
        declared.extend(distribution(requirement) for requirement in extra)
    assert sorted(set(declared) & BANNED_DISTRIBUTIONS) == []
    assert "litellm" not in [distribution(requirement) for requirement in project["dependencies"]], "LiteLLM — только extra шлюза: отдельный процесс (ADR-0012), не зависимость ядра"


def test_only_the_gateway_package_knows_the_model_protocol():
    offenders: dict[str, list[str]] = {}
    for path in sources():
        relative = path.relative_to(ROOT).as_posix()
        if relative.startswith("chebubryator3000/core/gateway/"):
            continue
        text = path.read_text(encoding="utf-8")
        hits = [marker for marker in PROVIDER_MARKERS if marker in text]
        if hits:
            offenders[relative] = hits
    assert offenders == {}, f"Протокол моделей вне шлюза: {offenders}"


def test_sandbox_has_no_network_by_default_and_allowlist_needs_a_configured_proxy(tmp_path):
    runtime = ContainerRuntime("docker", "example/sandbox")
    argv, _mount, _env = runtime.build(ExecSpec(command="echo hello", workspace=tmp_path))
    assert argv[argv.index("--network") + 1] == "none" and not any(str(arg).startswith(("HTTP_PROXY=", "HTTPS_PROXY=")) for arg in argv)
    with pytest.raises(ValueError):  # fail-closed: без настроенной сети и прокси allowlist не включается
        runtime.build(ExecSpec(command="curl https://example.com", workspace=tmp_path, network="allowlist"))
    proxied = ContainerRuntime("docker", "example/sandbox", network_name="chebubryator3000-egress", proxy_url="http://127.0.0.1:8080")
    argv, _mount, _env = proxied.build(ExecSpec(command="curl https://example.com", workspace=tmp_path, network="allowlist"))
    assert argv[argv.index("--network") + 1] == "chebubryator3000-egress" and "HTTPS_PROXY=http://127.0.0.1:8080" in argv and "NO_PROXY=127.0.0.1,localhost" in argv, "исходящие — только через allowlist-прокси (FR-SBX-003)"
