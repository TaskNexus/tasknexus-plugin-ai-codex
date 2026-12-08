# Codex CLI 输出录制

## 真实输出（codex-cli 0.146.0）

在 Windows 开发机上以空目录为 cwd、prompt 通过 stdin 传入录制。本机 Codex 配置的模型服务 API Key 无效，两次运行都以 401 失败（退出码 1，stderr 为空），因此只得到了失败路径的真实输出：

| 文件 | 命令 | stdin |
| :-- | :-- | :-- |
| `first_turn_auth_error.jsonl` | `codex exec --json --skip-git-repo-check -s read-only -` | `Reply with exactly: OK` |
| `resume_auth_error.jsonl` | `codex exec --json --skip-git-repo-check -s read-only resume 01a254cd-a5f9-7313-94c8-2dc17659bbc6 -` | `Reply with exactly: OK` |

这两份输出确认了：

- `thread.started.thread_id` 是会话 ID，续聊时 CLI 报告同一个 `thread_id`；
- `-s` 放在 `resume` 之前、`--json` / `--skip-git-repo-check` 放在 `resume` 之前都能被接受，`-` 在 `exec resume` 中同样从 stdin 读 prompt；
- 重试中的临时错误以 `{"type":"error","message":"Reconnecting... n/5 ..."}` 输出，最终失败输出一条 `error` 和一条 `turn.failed`（消息相同）；
- `item.completed` 中 `type=error` 的条目是非致命提示。

另外还验证过 `codex exec resume [选项] <id> -` 的顺序（`-c sandbox_mode="read-only"` 放在 `resume` 之后）也能工作，输出与 `resume_auth_error.jsonl` 相同，未单独保存。

脱敏：模型服务地址替换为 `https://api.example.invalid/v1/responses`，`request id` 替换为 `<REDACTED_REQUEST_ID>`。

## 来自文档（需在 Runner 中重新录制）

`doc_tool_call.jsonl` **不是真实输出**：按 OpenAI 非交互模式文档的 JSONL 示例和 `codex-rs/exec/src/exec_events.rs` 的事件结构手写，覆盖 `reasoning`、`command_execution`、`mcp_tool_call`、`agent_message` 与 `turn.completed`。在 Runner 中配置好凭证后，应以「列出当前目录文件」这类 prompt 重新录制成功路径并替换它。
