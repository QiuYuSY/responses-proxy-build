# responses-proxy (namespace tools patch) — Linux ARM64 build

Builds a patched copy of [QiuYuSY/responses-proxy](https://github.com/QiuYuSY/responses-proxy)
that forwards Codex `namespace` tools (MCP / node_repl) to Chat Completions and maps
the calls back, so the model can actually see and call `mcp__node_repl__js`.

## How to build

Actions → **Build patched responses-proxy (Linux ARM64)** → Run workflow.

Artifacts / Releases will contain `responses-proxy-linux-arm64`.

## What the patch changes

- `src/convert/tool_map.rs` (new): flat name `<->` (namespace, name) registry
- `src/convert/request.rs`: flatten `ToolRequest::Namespace` members into function/custom tools;
  flatten namespaced `function_call` / `custom_tool_call` inputs back
- `src/convert/response.rs`, `src/types/streaming.rs`, `src/handlers/responses.rs`:
  restore `name` + `namespace` on outgoing `function_call` items

## Use

```bash
chmod +x responses-proxy-linux-arm64
./responses-proxy-linux-arm64 -c config.yaml   # same config as before
```

Then point Codex at the proxy and start a new conversation.
