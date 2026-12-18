# EPMCDME-12619: Context variables not resolved in iteratee states

## Problem

In an agent state with `resolve_dynamic_values_in_prompt: true` and an iterated item, `AgentNode.get_task` (`src/codemie/workflows/nodes/agent_node.py:110-146`) appends `Current task: {item}` to the prompt and only then renders the whole string as a Jinja template (`:133-144`). Item text with invalid Jinja (Jira wiki `{{TI: In Progress}}`, likely an unbalanced `{%` or `{#`) makes `Template()` raise in `_resolve_dynamic_values` (`src/codemie/service/tools/dynamic_value_utils.py:447-466`). The renderer falls back to the raw string, so every placeholder stays literal, including ones unrelated to the item. The only trace is a warning that names the key `string_value`. Valid markup such as `{{Applied}}` renders as empty text inside the item.

The failure depends on item content, not timing. That is why identical configs behave differently between runs. The race on the shared `parallel_context` is out of scope.

## Approach

1. **Render the workflow task template alone.** In `get_task`, the `Current task: ...` and `File attached:` suffixes are appended after rendering. The item text reaches the prompt verbatim and cannot affect resolution. The item-key merge into the render context (`ctx.update(current_task)`) stays, so `{{field}}` placeholders that refer to item fields still resolve.
2. **Log substitution at the node.** When resolution runs, `get_task` logs one line with the node name, iteration number and total (when present), the resolved variable names, and the missing variable names. It logs at warning level when any name is missing or the template cannot be parsed, and at info level otherwise. Names come from Jinja variable analysis of the template (additive helper; `jinja_analysis.py` may be reused). Values are never logged.
3. **No change to the shared renderer's behavior.** `dynamic_value_utils` keeps its fallback-to-raw and empty-on-missing semantics (locked by `test_dynamic_value_utils.py:60`, `:156-162`). Its 35+ callers (workflows, MCP, hedging) are unaffected.

## Acceptance criteria

- AC1: With `resolve_dynamic_values_in_prompt` on and an item whose text contains `{{TI: In Progress}}`, `get_task` resolves every context placeholder in the task template. (story AC: ticket "root cause confirmed")
- AC2: The item text appears in the prompt verbatim after `Current task:`, including `{{Applied}}`, `{{TI: In Progress}}`, `{% x %}` and `{# x`.
- AC3: A regression test fails on the current code and passes after the change, driving `AgentNode.get_task` with a dict item that contains invalid Jinja.
- AC4: `get_task` emits a log line per resolution with node name, iteration number, resolved names and missing names. A test asserts the content for a resolved case and a missing-variable case.
- AC5: If the task template itself fails to parse, a warning names the node and iteration, and the prompt stays unrendered as today.
- AC6: Output for items and file attachments without markup is unchanged. `test_agent_node_context.py` (TC_ANC_001-004), `test_dynamic_value_utils.py`, `test_dynamic_value_resolution.py` and `test_iteration_map_reduce.py` pass without edits.

## Non-goals

- NG1: The shared `parallel_context` race for `max_concurrency > 1`. It is a separate follow-up.
- NG2: Any change to `dynamic_value_utils.py` semantics (fallback-to-raw, empty-on-missing, secure or sandboxed rendering, placeholder-only substitution).
- NG3: `tool_node.py` (`:518` tool args, `:552` tool output) and MCP or hedging callers, which share the pattern but not the item-append defect.
- NG4: Rendering of context values in the recursive resolver (`dynamic_value_utils.py:216-284`).
- NG5: The in-place mutation of the shared context store by `ctx.update(current_task)` (`agent_node.py:143`).
- NG6: UI and other repositories.

## Decisions

- Append the item and file lines after rendering, over escaping the item text or switching the renderer: it touches only `get_task` and leaves the shared contract alone.
- Apply that ordering to both the item and the file-attachment suffix, over the item alone: both are appended before rendering in the same function.
- Keep empty-on-missing rendering and report missing names in the log, over keeping the literal placeholder: the shared tests lock empty-on-missing.
- Do the logging in the node layer, over the shared renderer: only the node knows the iteration and node name, and the renderer is shared.
- Leave `tool_node.py` out, over fixing the sibling pattern: no item text is appended there, and the user asked for minimal blast radius.
- Fix scope: Jinja render failure and logging only; the parallel_context race stays out. — user

## Open risks

- Item field values referenced as `{{field}}` still pass through the recursive context resolver (`_resolve_template_with_context`). A field value holding `{{Applied}}` can still render empty, and one holding `{{TI: In Progress}}` is kept raw with a warning. This does not break other placeholders.
- The `{%` and `{#` triggers are unverified. The regression test covers them.
- Assumption: no workflow relies on placeholders inside the item text being rendered. The old behavior did render them.
