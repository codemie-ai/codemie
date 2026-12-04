# Troubleshooting

## 12.1 Common Issues

### Validation Errors

- **Undefined references**: Ensure all IDs are defined before use
- **Invalid YAML syntax**: Check indentation and special characters
- **Missing required fields**: Review configuration requirements
- **Schema validation failures**: Verify structure matches schema

### Execution Errors

- **State not found**: Check state ID references
- **Tool execution failures**: Verify tool arguments and permissions
- **Context access errors**: Ensure variables exist in context store
- **Timeout issues**: Adjust recursion limits and retry policies

### Tool Output Truncated

A tool result that starts with `Tool output is truncated. Ratio limit/used_tokens: ...` was cut at the output limit, so the model only saw part of it.

How to read the notice (it is at the end of the truncated output):

- **Ratio limit/used_tokens**: the share of the output that was kept. `0.4` means 40% of the tokens survived.
- **Limit and source**: the number of tokens kept and the setting it came from.
- **INCOMPLETE**: the output must not be used to rewrite or write back a whole page or document, because anything after the cut is missing.

Which setting to raise, by source label:

| Source label | Where to raise it |
|---|---|
| `workflow tool step tokens_size_limit` | `tokens_size_limit` on the tool in the workflow `tools` section |
| `workflow limit_tool_output_tokens` | `limit_tool_output_tokens` on the workflow assistant (default 10000) |
| `assistant tools_tokens_size_limit` | `tools_tokens_size_limit` in the assistant settings |
| `tool default` | No setting is applied: set `tools_tokens_size_limit` or `limit_tool_output_tokens`. Confluence page reads default to 20000 (other Confluence calls use the shared 30000); some other tools have their own default |

A tool step without `tokens_size_limit` is not truncated by the workflow (MCP tool steps keep the MCP default of 30000).

MCP tool output is the exception to the notice: it is cut at the MCP limit (30000 by default, or the assistant or workflow limit when set) and carries no limit, source label or INCOMPLETE warning. If an MCP tool result starts with `Tool output is truncated. Ratio limit/used_tokens: ...` and has no notice at its end, treat it as incomplete all the same.

Caveat: a larger limit lets more of the output reach the model, and a very large one can exceed the model context window. Raise the limit only as far as the task needs, or ask the tool for less data (a narrower query, a specific section or page).

The public guide on docs.codemie.ai is outside this repository and is not updated here.

### Memory Issues

- **Token limit exceeded**: Enable summarization or reduce context
- **Context too large**: Clear unnecessary data between states
- **History accumulation**: Configure memory limits appropriately

## 12.2 Debugging Techniques

- Enable verbose logging
- Use workflow visualization
- Check execution state history
- Monitor context store changes
- Review error messages and stack traces

## 12.3 Validation Process

- YAML format validation
- Schema validation against JSON Schema
- Cross-reference validation (IDs exist)
- Resource availability validation (assistants, tools, datasources)
- Circular dependency detection

---

## Need More Help?

- Review the [Introduction](01_introduction.md) for basic concepts
- Check [Configuration Reference](02_configuration_reference.md) for detailed configuration options
- See [Complete Examples](10_examples.md) for working examples
- Consult [Best Practices](09_best_practices.md) for recommendations

---

**Version**: 1.0
**Last Updated**: 2025-01-20
