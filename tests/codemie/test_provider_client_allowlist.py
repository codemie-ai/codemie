# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""EPMCDME-18314: provider clients are built only in the allow-listed functions.

Every other model call must go through the managed LiteLLM route. To add an exception, add the
(module, function) pair here together with an inventory row in
.ai-run/guides/integration/direct-provider-access.md. What the scanner cannot see is listed there too.
"""

from __future__ import annotations

import ast
import functools
import pathlib

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src"
GUIDE = ".ai-run/guides/integration/direct-provider-access.md"
MODULE_SCOPE = "<module>"

PROVIDER_CLIENTS = frozenset(
    {
        "AzureChatOpenAI",
        "ChatOpenAI",
        "AzureOpenAIEmbeddings",
        "OpenAIEmbeddings",
        "OpenAI",
        "AsyncOpenAI",
        "AzureOpenAI",
        "AsyncAzureOpenAI",
        "ChatAnthropic",
        "ChatAnthropicVertex",
        "Anthropic",
        "AsyncAnthropic",
        "ChatVertexAI",
        "VertexAIEmbeddings",
        "BedrockEmbeddings",
        "ChatBedrockConverse",
        "PromptCachingChatBedrockConverse",
    }
)

# LiteLLM SDK calls reach the provider itself unless api_base points at the proxy.
LITELLM_SDK_CALLS = frozenset(
    {
        "completion",
        "acompletion",
        "text_completion",
        "atext_completion",
        "embedding",
        "aembedding",
        "transcription",
        "atranscription",
        "image_generation",
        "aimage_generation",
        "responses",
        "aresponses",
    }
)

# (module under src/, qualified function) pairs, so a new construction elsewhere in the same file still fails.
ALLOWED_CALL_SITES = frozenset(
    {
        ("codemie/core/dependecies.py", "get_embeddings_model"),
        ("codemie/core/dependecies.py", "get_llm_by_credentials_raw"),
        ("codemie/core/dependecies.py", "get_vertex_llm"),
        ("codemie/core/dependecies.py", "get_bedrock_llm"),
        ("codemie/core/dependecies.py", "get_anthropic_llm"),
        ("codemie/core/dependecies.py", "get_stt_openai_client"),
        ("codemie/enterprise/litellm/stt_client.py", "get_litellm_stt_client"),
        ("codemie/enterprise/switchyard/llm_clients.py", "_ClassifierLlmClient._call_litellm"),
        ("codemie_tools/data_management/file_system/image_generator.py", "LiteLLMImageGenerator.__init__"),
    }
)

Call = tuple[str, int, str, str]


def _import_aliases(tree: ast.AST) -> tuple[dict[str, str], set[str]]:
    """Local names bound to provider clients or LiteLLM SDK calls, and the local names of the litellm module."""
    names: dict[str, str] = {}
    litellm_modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                local = alias.asname or alias.name
                if alias.name in PROVIDER_CLIENTS:
                    names[local] = alias.name
                elif node.module == "litellm" and alias.name in LITELLM_SDK_CALLS:
                    names[local] = f"litellm.{alias.name}"
        elif isinstance(node, ast.Import):
            litellm_modules.update(alias.asname or alias.name for alias in node.names if alias.name == "litellm")
    return names, litellm_modules


def _client_name(func: ast.expr, names: dict[str, str], litellm_modules: set[str]) -> str | None:
    if isinstance(func, ast.Name):
        resolved = names.get(func.id, func.id)
        return resolved if resolved in PROVIDER_CLIENTS or resolved.startswith("litellm.") else None
    if isinstance(func, ast.Attribute):
        if func.attr in PROVIDER_CLIENTS:
            return func.attr
        if func.attr in LITELLM_SDK_CALLS and isinstance(func.value, ast.Name) and func.value.id in litellm_modules:
            return f"litellm.{func.attr}"
    return None


def find_provider_client_calls(source: str, path: str) -> list[Call]:
    """Return (path, line, client name, enclosing qualified function) for every provider client call."""
    tree = ast.parse(source, filename=path)
    names, litellm_modules = _import_aliases(tree)
    calls: list[Call] = []

    def visit(node: ast.AST, scope: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Call):
                client = _client_name(child.func, names, litellm_modules)
                if client:
                    calls.append((path, child.lineno, client, scope))
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                visit(child, child.name if scope == MODULE_SCOPE else f"{scope}.{child.name}")
            else:
                visit(child, scope)

    visit(tree, MODULE_SCOPE)
    return calls


def find_violations(calls: list[Call]) -> list[Call]:
    return [call for call in calls if (call[0], call[3]) not in ALLOWED_CALL_SITES]


@functools.cache
def _scan_src() -> tuple[Call, ...]:
    calls: list[Call] = []
    for file in sorted(SRC_ROOT.rglob("*.py")):
        relative = file.relative_to(SRC_ROOT).as_posix()
        calls.extend(find_provider_client_calls(file.read_text(encoding="utf-8"), relative))
    return tuple(calls)


GUARD = "guard_direct_provider"
# Allow-listed functions in this module are the direct-provider factories other code calls.
FACTORY_MODULE = "codemie/core/dependecies.py"
DIRECT_FACTORIES = frozenset(scope for path, scope in ALLOWED_CALL_SITES if path == FACTORY_MODULE)

FactoryCall = tuple[str, int, str, str, bool]


def _callee_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _calls_guard(node: ast.AST) -> bool:
    return any(isinstance(n, ast.Call) and _callee_name(n.func) == GUARD for n in ast.walk(node))


def find_factory_calls(source: str, path: str) -> list[FactoryCall]:
    """(path, line, factory, enclosing function, whether that function calls the guard) per factory call."""
    tree = ast.parse(source, filename=path)
    found: list[FactoryCall] = []

    def visit(node: ast.AST, scope: str, guarded: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Call) and _callee_name(child.func) in DIRECT_FACTORIES:
                found.append((path, child.lineno, _callee_name(child.func), scope, guarded))
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = child.name if scope == MODULE_SCOPE else f"{scope}.{child.name}"
                visit(child, name, _calls_guard(child))
            else:
                visit(child, scope, guarded)

    visit(tree, MODULE_SCOPE, False)
    return found


def factories_guarded_inside(source: str) -> set[str]:
    tree = ast.parse(source)
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in DIRECT_FACTORIES
        and _calls_guard(node)
    }


def find_unguarded_factory_calls(calls: list[FactoryCall], guarded_inside: set[str]) -> list[FactoryCall]:
    return [
        call
        for call in calls
        if call[2] not in guarded_inside and not call[4] and call[3].split(".")[-1] not in DIRECT_FACTORIES
    ]


def test_scanner_flags_client_outside_allowlist():
    calls = find_provider_client_calls("from openai import OpenAI\nclient = OpenAI(api_key='x')\n", "snippet.py")

    assert calls == [("snippet.py", 2, "OpenAI", MODULE_SCOPE)]


def test_scanner_flags_attribute_call():
    calls = find_provider_client_calls("import openai\nclient = openai.AsyncAzureOpenAI()\n", "snippet.py")

    assert calls == [("snippet.py", 2, "AsyncAzureOpenAI", MODULE_SCOPE)]


def test_scanner_flags_chat_anthropic_vertex():
    source = (
        "from langchain_google_vertexai.model_garden import ChatAnthropicVertex\n"
        "def build():\n"
        "    return ChatAnthropicVertex()\n"
    )

    assert find_provider_client_calls(source, "snippet.py") == [("snippet.py", 3, "ChatAnthropicVertex", "build")]


def test_scanner_resolves_import_alias():
    calls = find_provider_client_calls("from openai import AzureOpenAI as Client\nclient = Client()\n", "snippet.py")

    assert calls == [("snippet.py", 2, "AzureOpenAI", MODULE_SCOPE)]


def test_scanner_flags_litellm_sdk_calls():
    source = "import litellm as ll\nfrom litellm import acompletion as ac\nll.completion()\nac()\n"

    assert find_provider_client_calls(source, "snippet.py") == [
        ("snippet.py", 3, "litellm.completion", MODULE_SCOPE),
        ("snippet.py", 4, "litellm.acompletion", MODULE_SCOPE),
    ]


def test_scanner_ignores_unrelated_completion_calls():
    source = "client.chat.completions.create()\nother.completion()\n"

    assert find_provider_client_calls(source, "snippet.py") == []


def test_scanner_reports_qualified_function():
    source = "class Factory:\n    def build(self):\n        return AzureChatOpenAI()\n"

    assert find_provider_client_calls(source, "snippet.py") == [("snippet.py", 3, "AzureChatOpenAI", "Factory.build")]


def test_allowed_module_admits_only_listed_functions():
    allowed = ("codemie/core/dependecies.py", 10, "AzureChatOpenAI", "get_llm_by_credentials_raw")
    unlisted = ("codemie/core/dependecies.py", 20, "AzureOpenAI", "new_unguarded_helper")

    assert find_violations([allowed, unlisted]) == [unlisted]


def test_no_provider_client_outside_allowlist():
    violations = find_violations(list(_scan_src()))

    assert not violations, (
        "Provider clients must be built only through the managed LiteLLM route. "
        f"Direct construction found at: {', '.join(f'src/{p}:{line} {name} in {scope}' for p, line, name, scope in violations)}. "
        f"Route the call through LiteLLM, or record an approved exception in {GUIDE} "
        "and add the (module, function) pair to ALLOWED_CALL_SITES."
    )


def test_allowlist_has_no_stale_entries():
    used = {(path, scope) for path, _, _, scope in _scan_src()}

    assert used >= ALLOWED_CALL_SITES, f"Remove stale ALLOWED_CALL_SITES entries: {sorted(ALLOWED_CALL_SITES - used)}"


def test_factory_scanner_flags_unguarded_caller():
    source = (
        "def guarded():\n"
        "    guard_direct_provider('stt', 'azure_openai', 'whisper')\n"
        "    return get_llm_by_credentials_raw('m')\n"
        "def unguarded():\n"
        "    return deps.get_llm_by_credentials_raw('m')\n"
    )

    calls = find_factory_calls(source, "snippet.py")

    assert find_unguarded_factory_calls(calls, set()) == [
        ("snippet.py", 5, "get_llm_by_credentials_raw", "unguarded", False)
    ]
    assert find_unguarded_factory_calls(calls, {"get_llm_by_credentials_raw"}) == []


def test_direct_factory_calls_are_guarded():
    """A new caller of a direct factory must go through guard_direct_provider (strict 503, fallback log)."""
    guarded_inside = factories_guarded_inside((SRC_ROOT / FACTORY_MODULE).read_text(encoding="utf-8"))
    calls: list[FactoryCall] = []
    for file in sorted(SRC_ROOT.rglob("*.py")):
        calls.extend(find_factory_calls(file.read_text(encoding="utf-8"), file.relative_to(SRC_ROOT).as_posix()))

    unguarded = find_unguarded_factory_calls(calls, guarded_inside)

    assert not unguarded, (
        "Direct provider factories must be called behind guard_direct_provider: "
        f"{', '.join(f'src/{p}:{line} {name} in {scope}' for p, line, name, scope, _ in unguarded)}."
    )


def test_stt_factory_guards_itself():
    assert "get_stt_openai_client" in factories_guarded_inside((SRC_ROOT / FACTORY_MODULE).read_text(encoding="utf-8"))
