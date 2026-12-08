# tasknexus-plugin-ai-codex

TaskNexus AI 底座插件（`ai` 2.x）的 OpenAI Codex CLI 厂商插件。纯后端，没有前端工程，也没有数据库迁移。

- 插件 ID：`ai_codex`
- 服务名：`ai.provider.codex`（底座通过 `list_services("ai.provider.")` 发现）
- 契约：底座仓库 `docs/RUNTIME_CONTRACT.md` 第 1 节
- 实测版本：codex-cli 0.146.0

本插件只负责把一次运行请求翻译成命令行、把 CLI 的 stdout 翻译成底座事件；进程的启动、`cwd`、`HOME`、环境变量、超时与取消都由底座 / Runner 处理。

## 命令

首轮：

```text
codex exec --json --skip-git-repo-check [-m <模型>] (-s <沙箱> | --dangerously-bypass-approvals-and-sandbox) [全局 extra_args...] -
```

续聊：

```text
codex exec --json --skip-git-repo-check [-m <模型>] (-s <沙箱> | --dangerously-bypass-approvals-and-sandbox) [全局 extra_args...] resume <thread_id> -
```

- 末尾的 `-` 让 Codex 从 **stdin** 读取 prompt（首轮和 `exec resume` 都已实测）。
- `-s/--sandbox` 不是全局参数，`exec resume` 之后写 `-s` 会报 `unexpected argument`；官方文档要求覆盖沙箱时把 `--sandbox` 写在 `resume` 之前。`--json`、`-m`、`--skip-git-repo-check` 放在 `resume` 前后都可以。因此本插件把所有厂商参数和 `extra_args` 都放在 `resume` 之前，`extra_args` 可以使用 `exec` 的任何选项（如 `-c key=value`、`--add-dir`）。
- `--skip-git-repo-check`：工作目录不一定是 Git 仓库。
- 版本检测：`codex --version`。

事件映射：

| CLI 输出 | 底座事件 |
| :-- | :-- |
| `thread.started` 的 `thread_id` | `session` |
| `item.completed` → `agent_message` | `delta`（Codex 不输出逐字增量，每条消息完成时整段输出） |
| `item.completed` → `reasoning` | `thought` |
| `item.started` → `command_execution` / `mcp_tool_call` / `web_search` / `collab_tool_call` | `tool_call` |
| 上述条目及 `file_change` 的 `item.completed` | `tool_result`（没有 `item.started` 时先补发 `tool_call`） |
| `turn.completed` | `message`（最后一条 `agent_message`，与 `-o/--output-last-message` 一致）+ `usage` |
| `turn.failed`、非重试类 `error` | `error`（相同消息只报一次） |

- `{"type":"error","message":"Reconnecting... n/5 ..."}` 是重试中的临时错误，不产生事件；进程非零退出且 stderr 为空时，`finalize` 用最后一条 stdout 错误作为错误信息（实测 401 时 stderr 为空）。
- `item.completed` 中 `type=error` 的条目是非致命提示（如模型元数据缺失），不产生事件。
- 工具名：命令执行为 `command_execution`，MCP 调用为 `mcp__<server>__<tool>`。
- `usage.input_tokens` 是全部输入，`cache_read_tokens` 取 `cached_input_tokens`（其中命中缓存的部分）。

## 续聊

`supports_native_session = true`。首轮从 `thread.started.thread_id` 取会话 ID，续聊时执行 `codex exec ... resume <thread_id> -`（已实测：续聊时 CLI 报告同一个 `thread_id`）。

会话文件保存在 `<home_dir>/.codex/sessions/` 下，所以续聊必须使用首轮相同的 `HOME`；Codex 续聊时会沿用会话保存的工作目录和沙箱，本插件每次都显式传入当前全局配置的沙箱。

## 选项与危险选项

| 选项 | 类型 | 默认 | 说明 |
| :-- | :-- | :-- | :-- |
| `sandbox` | select | `workspace-write` | 对应 `-s/--sandbox`：`read-only` / `workspace-write` / `danger-full-access` |
| `full_auto` | bool | `false` | 对应 `--dangerously-bypass-approvals-and-sandbox` |

- `sandbox=danger-full-access`：**危险**。命令不受文件系统和网络限制。
- `full_auto=true`：**危险**。不经审批、不经沙箱直接执行命令，开启后 `sandbox` 不再生效（不传 `-s`）。
- 关于 `--full-auto`：Codex 0.128 起该参数已弃用（0.146 中隐藏但仍接受，会打印警告），0.151 起移除；它原本等价于 `--sandbox workspace-write`，也就是本插件 `sandbox` 的默认值。因此 `full_auto` 选项改为映射到 `--dangerously-bypass-approvals-and-sandbox`，命令行中不会出现 `--full-auto`。
- `codex exec` 是非交互模式，不会弹出审批，超出沙箱的操作直接失败。

危险值只能在全局配置中设置，项目级无法设置任何选项。`extra_args` 同样只能在全局配置中设置。

## 凭证

`secret_env_keys`（项目级允许覆写的密钥）：`OPENAI_API_KEY`、`CODEX_API_KEY`（官方推荐自动化场景只给 Codex 进程设置 `CODEX_API_KEY`）。

使用 ChatGPT 账号时，进入 Runner 容器后以该 Agent 的 `HOME` 执行一次 `codex login`，凭证保存在 `<home_dir>/.codex/auth.json`，各 Agent 互相隔离。

## MCP 配置位置

底座不再管理 MCP。MCP 服务器写在 Codex 自己的配置文件里：

- `<home_dir>/.codex/config.toml` 的 `[mcp_servers.<名称>]` 段（或在 Runner 中以该 Agent 的 `HOME` 执行 `codex mcp add ...`）。
- 项目级 `.codex/config.toml` 中的 MCP 只对受信任的项目生效。

`home_dir` 默认是 `/data/home/<agent_id>`。

## 开发与测试

测试只依赖标准库，可以脱离宿主运行：

```bash
cd backend
python -m unittest tasknexus_ai_codex.tests -v
```

`backend/tasknexus_ai_codex/fixtures/` 下有真实 CLI 输出和按文档手写的输出，说明见该目录的 `README.md`。**成功路径（正文、工具调用、用量）的 fixture 来自文档，需要在 Runner 中配置凭证后重新录制。**

打包：

```bash
python ops/plugins/build_plugin.py tasknexus-plugin-ai-codex --strict-imports
```
