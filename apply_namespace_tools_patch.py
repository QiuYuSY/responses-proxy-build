#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
给 QiuYuSY/responses-proxy 打补丁：支持 Codex 的 namespace 工具。

背景：codex 会把 MCP 工具包成 Responses 的 `namespace` 工具（外加 tool_search）。
本代理只转发 function/custom，namespace 被静默丢弃，导致模型看不到 node_repl 的 js 工具。

补丁内容：
  1. 新增 src/convert/tool_map.rs：扁平名 <-> (namespace, name) 映射
  2. src/convert.rs：注册模块
  3. src/convert/request.rs：
     - 把 ToolRequest::Namespace 里的每个工具拍平成 chat function/custom
     - 输入历史里的 function_call/custom_tool_call 带 namespace 时，转回扁平名
  4. src/convert/response.rs：把 chat tool_calls 的扁平名还原成 name + namespace
  5. src/types/streaming.rs：3 处流式 function_call item 还原 namespace
  6. src/handlers/responses.rs：1 处收尾 function_call item 还原 namespace

用法：
  python3 apply_namespace_tools_patch.py --repo ~/responses-proxy --dry-run
  python3 apply_namespace_tools_patch.py --repo ~/responses-proxy
然后：
  cd ~/responses-proxy && cargo build --release
"""

import argparse
import os
import re
import sys

TOOL_MAP_RS = r'''//! Flat-name mapping for Responses "namespace" tools.
//!
//! Codex wraps MCP tools in a Responses `namespace` tool. Chat Completions has
//! no such concept, so we flatten `{namespace}__{name}` into a regular
//! function name and remember the mapping. The response converters use it to
//! put `name` + `namespace` back on the `function_call` item, which is what
//! codex needs in order to dispatch the call.

use std::collections::HashMap;
use std::sync::Mutex;
use std::sync::OnceLock;

fn registry() -> &'static Mutex<HashMap<String, (String, String)>> {
    static REGISTRY: OnceLock<Mutex<HashMap<String, (String, String)>>> = OnceLock::new();
    REGISTRY.get_or_init(|| Mutex::new(HashMap::new()))
}

fn sanitize(value: &str) -> String {
    let mut out = String::with_capacity(value.len());
    for ch in value.chars() {
        if ch.is_ascii_alphanumeric() || ch == '_' || ch == '-' {
            out.push(ch);
        } else {
            out.push('_');
        }
    }
    out
}

/// Flatten `namespace` + tool name into a chat-completions-safe function name
/// and register the reverse mapping.
pub fn flatten(namespace: &str, name: &str) -> String {
    let mut flat = sanitize(namespace);
    flat.push_str("__");
    flat.push_str(&sanitize(name));
    if flat.len() > 64 {
        flat.truncate(64);
    }
    registry()
        .lock()
        .unwrap()
        .insert(flat.clone(), (namespace.to_string(), name.to_string()));
    tracing::debug!("flattened namespaced tool: {namespace} / {name} -> {flat}");
    flat
}

/// Look up the namespace/name pair for a flattened chat tool name.
pub fn lookup(flat: &str) -> Option<(String, String)> {
    registry().lock().unwrap().get(flat).cloned()
}

/// Split a chat tool name into `(name, namespace)` for a Responses item.
pub fn split_flat(flat: &str) -> (String, Option<String>) {
    match lookup(flat) {
        Some((namespace, name)) => {
            tracing::debug!("mapped tool call back: {flat} -> {namespace} / {name}");
            (name, Some(namespace))
        }
        None => (flat.to_string(), None),
    }
}
'''


def fail(msg):
    print("ERROR: " + msg, file=sys.stderr)
    sys.exit(1)


def read(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def write(path, text):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def replace_once(text, old, new, label):
    count = text.count(old)
    if count != 1:
        fail("%s：期望匹配 1 处，实际 %d 处。仓库版本可能和补丁不匹配。" % (label, count))
    return text.replace(old, new, 1)


def patch_request_tools(text):
    pattern = re.compile(
        r"(?s)        tools: req\.tools\.and_then\(\|tools\| \{.*?\}\),\n        tool_choice: "
    )
    new_block = '''        tools: req.tools.and_then(|tools| {
            let allow = &state.config().allowed_tool_types;
            let allow_function = allow.contains(&"function".to_string());
            let allow_custom = allow.contains(&"custom".to_string());
            let mut converted: Vec<chat::ToolRequest> = Vec::new();
            for tool in tools.iter() {
                match tool {
                    crate::types::tool::ToolRequest::Function(f) => {
                        if allow_function {
                            converted.push(chat::ToolRequest::Function {
                                function: chat::FunctionTool {
                                    name: f.name.clone().unwrap_or_default(),
                                    description: f.description.clone(),
                                    parameters: f.parameters.clone(),
                                    strict: f.strict,
                                },
                            });
                        }
                    }
                    crate::types::tool::ToolRequest::Custom(c) => {
                        if allow_custom {
                            converted.push(chat::ToolRequest::Custom {
                                custom: chat::CustomTool {
                                    name: c.name.clone().unwrap_or_default(),
                                    description: c.description.clone(),
                                    format: c.format.as_ref().map(|f| match f {
                                        crate::types::tool::CustomToolFormat::Text(_) => {
                                            chat::CustomToolFormat::Text
                                        }
                                        crate::types::tool::CustomToolFormat::Grammar(g) => {
                                            chat::CustomToolFormat::Grammar {
                                                grammar: chat::Grammar {
                                                    definition: g.definition.clone(),
                                                    syntax: g.syntax.clone(),
                                                },
                                            }
                                        }
                                    }),
                                },
                            });
                        }
                    }
                    crate::types::tool::ToolRequest::Namespace(ns) => {
                        let ns_name = ns.name.as_deref().unwrap_or("");
                        // The default namespace holds native tools (shell, apply_patch, ...).
                        // Keep their names untouched: codex dispatches them without a namespace.
                        let default_ns = ns_name.is_empty() || ns_name == "functions";
                        if let Some(items) = ns.tools.as_ref() {
                            for item in items {
                                match item {
                                    crate::types::tool::NamespaceToolItem::Function(f) => {
                                        if allow_function {
                                            let chat_name = if default_ns {
                                                f.name.clone()
                                            } else {
                                                crate::convert::tool_map::flatten(ns_name, &f.name)
                                            };
                                            converted.push(chat::ToolRequest::Function {
                                                function: chat::FunctionTool {
                                                    name: chat_name,
                                                    description: f.description.clone(),
                                                    parameters: f.parameters.clone(),
                                                    strict: f.strict,
                                                },
                                            });
                                        }
                                    }
                                    crate::types::tool::NamespaceToolItem::Custom(c) => {
                                        if allow_custom {
                                            let chat_name = if default_ns {
                                                c.name.clone()
                                            } else {
                                                crate::convert::tool_map::flatten(ns_name, &c.name)
                                            };
                                            converted.push(chat::ToolRequest::Custom {
                                                custom: chat::CustomTool {
                                                    name: chat_name,
                                                    description: c.description.clone(),
                                                    format: c.format.as_ref().map(|f| match f {
                                                        crate::types::tool::CustomToolFormat::Text(_) => {
                                                            chat::CustomToolFormat::Text
                                                        }
                                                        crate::types::tool::CustomToolFormat::Grammar(g) => {
                                                            chat::CustomToolFormat::Grammar {
                                                                grammar: chat::Grammar {
                                                                    definition: g.definition.clone(),
                                                                    syntax: g.syntax.clone(),
                                                                },
                                                            }
                                                        }
                                                    }),
                                                },
                                            });
                                        }
                                    }
                                }
                            }
                        }
                    }
                    _ => {}
                }
            }
            if converted.is_empty() {
                None
            } else {
                Some(converted)
            }
        }),
        tool_choice: '''
    if len(pattern.findall(text)) != 1:
        fail("request.rs：没找到 tools 转换块（或匹配到多处）")
    return pattern.sub(new_block, text, count=1)


def patch_request_input_calls(text):
    old_fc = '''                InputItem::FunctionCall(fc) => {
                    pending_tool_calls.push(chat::ToolCallRequest::Function {
                        id: fc.call_id.clone(),
                        function: chat::ToolCallFunction {
                            name: fc.name.clone(),
                            arguments: fc.arguments.clone(),
                        },
                    });
                }'''
    new_fc = '''                InputItem::FunctionCall(fc) => {
                    let chat_name = match fc.namespace.as_deref() {
                        Some(ns) if !ns.is_empty() && ns != "functions" => {
                            crate::convert::tool_map::flatten(ns, &fc.name)
                        }
                        _ => fc.name.clone(),
                    };
                    pending_tool_calls.push(chat::ToolCallRequest::Function {
                        id: fc.call_id.clone(),
                        function: chat::ToolCallFunction {
                            name: chat_name,
                            arguments: fc.arguments.clone(),
                        },
                    });
                }'''
    text = replace_once(text, old_fc, new_fc, "request.rs：FunctionCall 输入")

    old_ctc = '''                InputItem::CustomToolCall(ctc) => {
                    pending_tool_calls.push(chat::ToolCallRequest::Function {
                        id: ctc.call_id.clone(),
                        function: chat::ToolCallFunction {
                            name: ctc.name.clone(),
                            arguments: ctc.input.clone(),
                        },
                    });
                }'''
    new_ctc = '''                InputItem::CustomToolCall(ctc) => {
                    let chat_name = match ctc.namespace.as_deref() {
                        Some(ns) if !ns.is_empty() && ns != "functions" => {
                            crate::convert::tool_map::flatten(ns, &ctc.name)
                        }
                        _ => ctc.name.clone(),
                    };
                    pending_tool_calls.push(chat::ToolCallRequest::Function {
                        id: ctc.call_id.clone(),
                        function: chat::ToolCallFunction {
                            name: chat_name,
                            arguments: ctc.input.clone(),
                        },
                    });
                }'''
    text = replace_once(text, old_ctc, new_ctc, "request.rs：CustomToolCall 输入")

    # Second converter: items_to_chat_messages (12-space indentation)
    old_fc2 = '''            InputItem::FunctionCall(fc) => {
                pending_tool_calls.push(chat::ToolCallRequest::Function {
                    id: fc.call_id.clone(),
                    function: chat::ToolCallFunction {
                        name: fc.name.clone(),
                        arguments: fc.arguments.clone(),
                    },
                });
            }'''
    new_fc2 = '''            InputItem::FunctionCall(fc) => {
                let chat_name = match fc.namespace.as_deref() {
                    Some(ns) if !ns.is_empty() && ns != "functions" => {
                        crate::convert::tool_map::flatten(ns, &fc.name)
                    }
                    _ => fc.name.clone(),
                };
                pending_tool_calls.push(chat::ToolCallRequest::Function {
                    id: fc.call_id.clone(),
                    function: chat::ToolCallFunction {
                        name: chat_name,
                        arguments: fc.arguments.clone(),
                    },
                });
            }'''
    text = replace_once(text, old_fc2, new_fc2, "request.rs：items_to_chat_messages FunctionCall")

    old_ctc2 = '''            InputItem::CustomToolCall(ctc) => {
                pending_tool_calls.push(chat::ToolCallRequest::Function {
                    id: ctc.call_id.clone(),
                    function: chat::ToolCallFunction {
                        name: ctc.name.clone(),
                        arguments: ctc.input.clone(),
                    },
                });
            }'''
    new_ctc2 = '''            InputItem::CustomToolCall(ctc) => {
                let chat_name = match ctc.namespace.as_deref() {
                    Some(ns) if !ns.is_empty() && ns != "functions" => {
                        crate::convert::tool_map::flatten(ns, &ctc.name)
                    }
                    _ => ctc.name.clone(),
                };
                pending_tool_calls.push(chat::ToolCallRequest::Function {
                    id: ctc.call_id.clone(),
                    function: chat::ToolCallFunction {
                        name: chat_name,
                        arguments: ctc.input.clone(),
                    },
                });
            }'''
    return replace_once(text, old_ctc2, new_ctc2, "request.rs：items_to_chat_messages CustomToolCall")


def patch_response(text):
    old = '''                    chat::ToolCallResponse::Function { id, function } => {
                        output_items.push(OutputItem::FunctionCall(FunctionCall {
                            call_id: id.clone(),
                            name: function.name.clone(),
                            arguments: function.arguments.clone(),
                            id: Some(id.clone()),
                            namespace: None,
                            status: Some("completed".into()),
                        }));
                    }
                    chat::ToolCallResponse::Custom { id, custom } => {
                        output_items.push(OutputItem::CustomToolCall(CustomToolCall {
                            call_id: id.clone(),
                            name: custom.name.clone(),
                            input: custom.input.clone(),
                            id: Some(id.clone()),
                            namespace: None,
                        }));
                    }'''
    new = '''                    chat::ToolCallResponse::Function { id, function } => {
                        let (call_name, call_namespace) =
                            crate::convert::tool_map::split_flat(&function.name);
                        output_items.push(OutputItem::FunctionCall(FunctionCall {
                            call_id: id.clone(),
                            name: call_name,
                            arguments: function.arguments.clone(),
                            id: Some(id.clone()),
                            namespace: call_namespace,
                            status: Some("completed".into()),
                        }));
                    }
                    chat::ToolCallResponse::Custom { id, custom } => {
                        let (call_name, call_namespace) =
                            crate::convert::tool_map::split_flat(&custom.name);
                        output_items.push(OutputItem::CustomToolCall(CustomToolCall {
                            call_id: id.clone(),
                            name: call_name,
                            input: custom.input.clone(),
                            id: Some(id.clone()),
                            namespace: call_namespace,
                        }));
                    }'''
    return replace_once(text, old, new, "response.rs：tool_calls 转换")


def patch_streaming(text):
    # 1) close_tool_call: output_item.done
    old1 = '''    let fc_item = OutputItem::FunctionCall(item::FunctionCall {
        call_id: tc.id.clone(),
        name: tc.name.clone(),
        arguments: tc.arguments.clone(),
        id: Some(fc_id),
        namespace: None,
        status: Some("completed".into()),
    });'''
    new1 = '''    let (fc_name, fc_namespace) = crate::convert::tool_map::split_flat(&tc.name);
    let fc_item = OutputItem::FunctionCall(item::FunctionCall {
        call_id: tc.id.clone(),
        name: fc_name,
        arguments: tc.arguments.clone(),
        id: Some(fc_id),
        namespace: fc_namespace,
        status: Some("completed".into()),
    });'''
    text = replace_once(text, old1, new1, "streaming.rs：output_item.done")

    # 2) final output_items collection
    old2 = '''        output_items.push(OutputItem::FunctionCall(item::FunctionCall {
            call_id: tc.id.clone(),
            name: tc.name.clone(),
            arguments: tc.arguments.clone(),
            id: Some(fc_id),
            namespace: None,
            status: Some("completed".into()),
        }));'''
    new2 = '''        let (fc_name, fc_namespace) = crate::convert::tool_map::split_flat(&tc.name);
        output_items.push(OutputItem::FunctionCall(item::FunctionCall {
            call_id: tc.id.clone(),
            name: fc_name,
            arguments: tc.arguments.clone(),
            id: Some(fc_id),
            namespace: fc_namespace,
            status: Some("completed".into()),
        }));'''
    text = replace_once(text, old2, new2, "streaming.rs：最终 output_items")

    # 3) output_item.added on first delta
    old3 = '''            slot.fc_id.clone_from(&fc_id);
            events.push(StreamEvent::OutputItemAdded(event::OutputItemAdded {
                output_index: oi,
                item: OutputItem::FunctionCall(item::FunctionCall {
                    call_id: slot.id.clone(),
                    name: slot.name.clone(),
                    arguments: String::new(),
                    id: Some(fc_id),
                    namespace: None,
                    status: Some("in_progress".into()),
                }),'''
    new3 = '''            slot.fc_id.clone_from(&fc_id);
            let (slot_name, slot_namespace) =
                crate::convert::tool_map::split_flat(&slot.name);
            events.push(StreamEvent::OutputItemAdded(event::OutputItemAdded {
                output_index: oi,
                item: OutputItem::FunctionCall(item::FunctionCall {
                    call_id: slot.id.clone(),
                    name: slot_name,
                    arguments: String::new(),
                    id: Some(fc_id),
                    namespace: slot_namespace,
                    status: Some("in_progress".into()),
                }),'''
    return replace_once(text, old3, new3, "streaming.rs：output_item.added")


def patch_handler(text):
    old = '''        output_items.push(OutputItem::FunctionCall(FunctionCall {
            call_id: tc.id.clone(),
            name: tc.name.clone(),
            arguments: tc.arguments.clone(),
            id: Some(tc.fc_id.clone()),
            namespace: None,
            status: Some("completed".into()),
        }));'''
    new = '''        let (tc_name, tc_namespace) = crate::convert::tool_map::split_flat(&tc.name);
        output_items.push(OutputItem::FunctionCall(FunctionCall {
            call_id: tc.id.clone(),
            name: tc_name,
            arguments: tc.arguments.clone(),
            id: Some(tc.fc_id.clone()),
            namespace: tc_namespace,
            status: Some("completed".into()),
        }));'''
    return replace_once(text, old, new, "handlers/responses.rs：收尾 output_items")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=".", help="responses-proxy 仓库根目录")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    root = os.path.abspath(args.repo)
    paths = {
        "convert": os.path.join(root, "src", "convert.rs"),
        "request": os.path.join(root, "src", "convert", "request.rs"),
        "response": os.path.join(root, "src", "convert", "response.rs"),
        "streaming": os.path.join(root, "src", "types", "streaming.rs"),
        "handler": os.path.join(root, "src", "handlers", "responses.rs"),
    }
    for key, path in paths.items():
        if not os.path.isfile(path):
            fail("找不到 %s（%s），--repo 是不是指错了？" % (key, path))

    new_request = patch_request_tools(read(paths["request"]))
    new_request = patch_request_input_calls(new_request)
    new_response = patch_response(read(paths["response"]))
    new_streaming = patch_streaming(read(paths["streaming"]))
    new_handler = patch_handler(read(paths["handler"]))
    new_convert = replace_once(
        read(paths["convert"]),
        "mod request;\nmod response;",
        "mod request;\nmod response;\npub mod tool_map;",
        "convert.rs：注册 tool_map",
    )

    print("补丁预检全部通过：8 处替换都精确命中。")
    if args.dry_run:
        print("（dry-run，未写文件）")
        return

    write(paths["request"], new_request)
    write(paths["response"], new_response)
    write(paths["streaming"], new_streaming)
    write(paths["handler"], new_handler)
    write(paths["convert"], new_convert)
    tool_map_path = os.path.join(root, "src", "convert", "tool_map.rs")
    write(tool_map_path, TOOL_MAP_RS)

    print("已写入：")
    for path in list(paths.values()) + [tool_map_path]:
        print("  " + path)
    print("\n下一步：")
    print("  cd " + root)
    print("  cargo build --release")
    print("  # 用新二进制重启代理，然后在 Codex 里新建对话，用 @Browser 试")


if __name__ == "__main__":
    main()
