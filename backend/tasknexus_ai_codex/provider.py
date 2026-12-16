"""Codex CLI 适配器（只依赖标准库，契约见底座 docs/RUNTIME_CONTRACT.md 第 1 节）。

实测版本：codex-cli 0.146.0。

首轮：
    codex exec --json --skip-git-repo-check [-m <m>] (-s <sandbox> | --dangerously-bypass-approvals-and-sandbox)
               [extra_args...] -
续聊：
    codex exec --json --skip-git-repo-check [-m <m>] (-s <sandbox> | --dangerously-bypass-approvals-and-sandbox)
               [extra_args...] resume <thread_id> -

``-`` 表示从 stdin 读取 prompt（首轮与 ``exec resume`` 均已实测）。``-s`` 不是 ``exec`` 的全局参数，
``exec resume`` 之后不接受 ``-s``；官方文档要求覆盖沙箱时把 ``--sandbox`` 放在 ``resume`` 之前，
因此所有厂商参数和 extra_args 都放在 ``resume`` 子命令之前。
"""

from __future__ import annotations

import copy
import json
import re
import urllib.error
import urllib.request
from typing import Any

_ANSI_PATTERN = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")
_HTTPS_URL_PATTERN = re.compile(r"https://[^\s<>\"'`\x00-\x1f]+")
_DEVICE_CODE_PATTERN = re.compile(r"\b([A-Z0-9]{4,5}-[A-Z0-9]{4,5})\b")

PROVIDER_KEY = "codex"
SERVICE_NAME = f"ai.provider.{PROVIDER_KEY}"
DISPLAY_NAME = "Codex CLI"
DEFAULT_EXECUTABLE = "codex"
STDERR_TAIL_CHARS = 2000

SANDBOX_DEFAULT = "workspace-write"
SANDBOX_CHOICES = ("read-only", "workspace-write", "danger-full-access")
BYPASS_FLAG = "--dangerously-bypass-approvals-and-sandbox"
TRANSIENT_ERROR_PREFIX = "Reconnecting..."
TOOL_ITEM_TYPES = ("command_execution", "mcp_tool_call", "web_search", "file_change", "collab_tool_call")

_METADATA: dict[str, Any] = {
    "provider": PROVIDER_KEY,
    "display_name": DISPLAY_NAME,
    "icon": "icon-[ri--openai-line]",
    "default_executable": DEFAULT_EXECUTABLE,
    "default_runner": "vpn",
    "supports_native_session": True,
    "supports_model_override": True,
    "supports_dynamic_mcp": True,
    "supported_presets": {
        "execution_mode": ["read_only", "workspace_edit", "auto"],
    },
    "suggested_models": ["gpt-6.2-sol", "gpt-6.2-astra"],
    "credential_fields": [
        {
            "key": "OPENAI_API_KEY",
            "label": "OpenAI API Key",
            "type": "secret",
            "placeholder": "sk-...",
            "description": "留空则使用 Runner HOME 中的 CLI 登录态。",
        },
        {
            "key": "CODEX_API_KEY",
            "label": "Codex API Key",
            "type": "secret",
            "placeholder": "sk-...",
            "description": "仅在需要单独覆盖 Codex 密钥时填写。",
        },
        {
            "key": "OPENAI_BASE_URL",
            "label": "API Base URL",
            "type": "url",
            "placeholder": "https://api.openai.com/v1",
            "description": "自定义中转或兼容网关地址；留空使用官方默认地址。",
        },
    ],
    "secret_env_keys": ["OPENAI_API_KEY", "CODEX_API_KEY"],
    "auth": {
        "modes": ["api_key", "browser_oauth"],
        "default_mode": "api_key",
        "browser_login": {
            "supported": True,
            "flow": "device_code",
            "label": "ChatGPT 账号设备码登录",
            "description": "在 Runner 容器中运行 codex login --device-auth，打开设备授权链接并输入一次性验证码后自动完成登录。",
            "input_placeholder": "",
            "supports_status": True,
            "supports_logout": True,
            "options": [],
        },
    },
    "option_fields": [
        {
            "key": "sandbox",
            "label": "沙箱策略",
            "type": "select",
            "scope": "runtime",
            "choices": [
                {"value": "read-only", "label": "只读"},
                {"value": "workspace-write", "label": "可写工作目录"},
                {"value": "danger-full-access", "label": "完全访问（危险）"},
            ],
            "default": SANDBOX_DEFAULT,
            "dangerous_values": ["danger-full-access"],
            "description": (
                "对应 -s/--sandbox，决定模型生成的命令在什么沙箱中执行。"
                "danger-full-access 不做任何文件系统和网络限制，只应在隔离的 Runner 中使用。"
            ),
        },
        {
            "key": "full_auto",
            "label": "跳过审批与沙箱",
            "type": "bool",
            "scope": "runtime",
            "default": False,
            "dangerous": True,
            "description": (
                "对应 --dangerously-bypass-approvals-and-sandbox：不经确认、不经沙箱直接执行命令，开启后「沙箱策略」不再生效。"
                "Codex 0.128 起 --full-auto 已弃用、0.151 起移除（它等价于 --sandbox workspace-write），因此本选项不再映射到 --full-auto。"
            ),
        },
    ],
}


def _tail(text: str, limit: int = STDERR_TAIL_CHARS) -> str:
    stripped = str(text or "").strip()
    if len(stripped) <= limit:
        return stripped
    return stripped[-limit:]


def _string_list(value: Any, field_name: str) -> list[str]:
    if value in (None, ""):
        return []
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{field_name} 必须是字符串列表。")
    return [str(item) for item in value]


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return None


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


class CodexProvider:
    """无状态 Provider，解析状态保存在 ``create_parse_state()`` 返回的 dict 中。"""

    def get_metadata(self) -> dict:
        return copy.deepcopy(_METADATA)

    def resolve_presets(self, presets: dict) -> dict:
        resolved: dict[str, Any] = {}
        execution_mode = str(presets.get("execution_mode") or "").strip()
        if execution_mode == "read_only":
            resolved["sandbox"] = "read-only"
            resolved["full_auto"] = False
        elif execution_mode == "workspace_edit":
            resolved["sandbox"] = "workspace-write"
            resolved["full_auto"] = False
        elif execution_mode == "auto":
            resolved["full_auto"] = True
        return resolved

    def create_parse_state(self) -> dict:
        return {
            "session_id": "",
            "error_emitted": False,
            "emitted_errors": [],
            "last_error_hint": "",
            "warnings": [],
            "started_tool_ids": [],
            "agent_message_count": 0,
            "last_agent_message": "",
            "thought_emitted": False,
        }

    def build_version_command(self, executable: str) -> list[str]:
        return [str(executable or DEFAULT_EXECUTABLE), "--version"]

    def build_auth_login_command(self, executable: str, login_options: dict | None = None) -> dict:
        return {
            "argv": [str(executable or DEFAULT_EXECUTABLE), "login", "--device-auth"],
            "use_pty": True,
            "flow": "device_code",
        }

    def parse_auth_output(self, output: str) -> dict:
        cleaned = _ANSI_PATTERN.sub("", str(output or ""))
        auth_url = ""
        for match in _HTTPS_URL_PATTERN.finditer(cleaned):
            candidate = match.group(0).rstrip(".,;:!?)]}'\"")
            if "openai.com" in candidate or not auth_url:
                auth_url = candidate
                if "openai.com" in candidate:
                    break
        code_match = _DEVICE_CODE_PATTERN.search(cleaned)
        return {
            "auth_url": auth_url,
            "user_code": code_match.group(1) if code_match else "",
            "needs_input": False,
            "input_prompt": "",
            "hint": "打开上方链接并输入一次性设备码确认授权，完成后本页面会自动更新状态。",
        }

    def build_auth_status_command(self, executable: str) -> list[str]:
        return [str(executable or DEFAULT_EXECUTABLE), "login", "status"]

    def parse_auth_status(self, return_code: int, stdout: str, stderr: str) -> dict:
        combined = _ANSI_PATTERN.sub("", f"{stdout or ''}\n{stderr or ''}").strip()
        lowered = combined.lower()
        if return_code == 0 and ("logged in" in lowered or combined):
            auth_method = "api_key" if "api key" in lowered else "browser_oauth"
            return {
                "logged_in": True,
                "auth_method": auth_method,
                "account": "",
                "detail": combined[:300],
                "error": "",
            }
        return {
            "logged_in": False,
            "auth_method": "none",
            "account": "",
            "detail": combined[:300],
            "error": "",
        }

    def build_auth_logout_command(self, executable: str) -> list[str]:
        return [str(executable or DEFAULT_EXECUTABLE), "logout"]

    def build_list_models_http_request(self, env: dict[str, str]) -> dict[str, Any]:
        api_key = str(env.get("OPENAI_API_KEY") or env.get("CODEX_API_KEY") or "").strip()
        if not api_key:
            raise ValueError("未配置 OPENAI_API_KEY 或 CODEX_API_KEY，无法从 OpenAI 接口拉取模型列表。")
        base_url = str(env.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").strip().rstrip("/")
        url = f"{base_url}/models" if base_url.endswith("/v1") else f"{base_url}/v1/models"
        return {
            "url": url,
            "headers": {
                "Accept": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            "timeout_seconds": 15,
        }

    def parse_models_http_response(self, body: str) -> list[str]:
        try:
            payload = json.loads(body)
        except ValueError:
            return []
        items = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            return []
        models: list[str] = []
        for item in items:
            if isinstance(item, dict) and item.get("id"):
                models.append(str(item["id"]).strip())
            elif isinstance(item, str) and item.strip():
                models.append(item.strip())
        return list(dict.fromkeys(models))

    def list_models(self, request: dict) -> list[str]:
        env = request.get("env") if isinstance(request.get("env"), dict) else {}
        spec = self.build_list_models_http_request(env)
        timeout = float(request.get("timeout_seconds") or spec["timeout_seconds"])
        proxy_url = str(request.get("proxy_url") or "").strip()
        http_request = urllib.request.Request(spec["url"], headers=spec["headers"], method="GET")
        open_request = (
            urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})).open
            if proxy_url
            else urllib.request.urlopen
        )
        try:
            with open_request(http_request, timeout=timeout) as response:
                body = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"拉取 Codex 模型列表失败（HTTP {exc.code}）。") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(f"拉取 Codex 模型列表失败：{exc}") from exc
        return self.parse_models_http_response(body)

    def build_command(self, request: dict) -> dict:
        prompt = str(request.get("prompt") or "")
        executable = str(request.get("executable") or "").strip() or DEFAULT_EXECUTABLE
        model = str(request.get("model") or "").strip()
        session_id = str(request.get("native_session_id") or "").strip()
        extra_args = _string_list(request.get("extra_args"), "extra_args")
        options = request.get("options") or {}
        if not isinstance(options, dict):
            raise ValueError("options 必须是对象。")

        sandbox = str(options.get("sandbox") or SANDBOX_DEFAULT).strip()
        if sandbox not in SANDBOX_CHOICES:
            raise ValueError(f"不支持的 Codex 沙箱策略：{sandbox}")
        full_auto = _as_bool(options.get("full_auto", False))

        argv = [executable, "exec", "--json", "--skip-git-repo-check"]
        if model:
            argv += ["-m", model]
        if full_auto:
            argv.append(BYPASS_FLAG)
        else:
            argv += ["-s", sandbox]
        extra_env: dict[str, str] = {}
        mcp_servers = request.get("mcp_servers") or []
        for server_index, server in enumerate(mcp_servers):
            name = str(server["name"])
            url = str(server["url"])
            argv += ["-c", f"mcp_servers.{name}.url={json.dumps(url, ensure_ascii=False)}"]
            headers = server.get("headers") or {}
            header_index = 0
            for header_name, header_value in headers.items():
                key_text = str(header_name)
                val_text = str(header_value)
                if key_text.lower() == "authorization" and val_text.lower().startswith("bearer "):
                    env_name = f"TN_MCP_TOKEN_{server_index}"
                    extra_env[env_name] = val_text[7:].strip()
                    argv += ["-c", f"mcp_servers.{name}.bearer_token_env_var={json.dumps(env_name)}"]
                else:
                    env_name = f"TN_MCP_HDR_{server_index}_{header_index}"
                    header_index += 1
                    extra_env[env_name] = val_text
                    argv += [
                        "-c",
                        f"mcp_servers.{name}.env_http_headers.{json.dumps(key_text)}={json.dumps(env_name)}",
                    ]
        argv += extra_args
        if session_id:
            argv += ["resume", session_id]
        argv.append("-")
        result: dict[str, Any] = {"argv": argv, "stdin": prompt}
        if extra_env:
            result["env"] = extra_env
        return result

    # ------------------------------------------------------------------ parse

    def parse_stdout_line(self, line: str, state: dict) -> list[dict]:
        try:
            text = str(line or "").strip()
            if not text:
                return []
            payload = json.loads(text)
        except (TypeError, ValueError):
            return []
        if not isinstance(payload, dict):
            return []
        try:
            return self._dispatch(payload, state)
        except Exception:  # noqa: BLE001 - 契约要求无法解析的行返回 []
            return []

    def finalize(self, return_code: int, stderr_text: str, state: dict) -> list[dict]:
        if return_code == 0 or state.get("error_emitted"):
            return []
        message = (
            _tail(stderr_text)
            or str(state.get("last_error_hint") or "").strip()
            or f"{DISPLAY_NAME} 进程异常退出（退出码 {return_code}）。"
        )
        state["error_emitted"] = True
        return [{"type": "error", "message": message}]

    # --------------------------------------------------------------- helpers

    def _dispatch(self, payload: dict, state: dict) -> list[dict]:
        event_type = payload.get("type")
        if event_type == "thread.started":
            return self._session_event(payload.get("thread_id"), state)
        if event_type == "item.started":
            return self._handle_item_started(payload.get("item"), state)
        if event_type == "item.completed":
            return self._handle_item_completed(payload.get("item"), state)
        if event_type == "turn.completed":
            return self._handle_turn_completed(payload, state)
        if event_type == "turn.failed":
            error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            message = str(error.get("message") or "").strip() or f"{DISPLAY_NAME} 本轮运行失败。"
            return self._error_event(message, state)
        if event_type == "error":
            message = str(payload.get("message") or "").strip()
            if not message:
                return []
            if message.startswith(TRANSIENT_ERROR_PREFIX):
                # 重试中的临时错误；真正失败时会再给出 error / turn.failed。
                state["last_error_hint"] = message
                return []
            return self._error_event(message, state)
        return []

    @staticmethod
    def _session_event(thread_id: Any, state: dict) -> list[dict]:
        value = str(thread_id or "").strip()
        if not value or state.get("session_id"):
            return []
        state["session_id"] = value
        return [{"type": "session", "native_session_id": value}]

    @staticmethod
    def _error_event(message: str, state: dict) -> list[dict]:
        emitted = state.setdefault("emitted_errors", [])
        state["last_error_hint"] = message
        if message in emitted:
            return []
        emitted.append(message)
        state["error_emitted"] = True
        return [{"type": "error", "message": message}]

    def _handle_item_started(self, item: Any, state: dict) -> list[dict]:
        if not isinstance(item, dict) or item.get("type") not in TOOL_ITEM_TYPES:
            return []
        return self._tool_call_event(item, state)

    def _handle_item_completed(self, item: Any, state: dict) -> list[dict]:
        if not isinstance(item, dict):
            return []
        item_type = item.get("type")
        if item_type == "agent_message":
            text = str(item.get("text") or "")
            if not text:
                return []
            prefix = "\n\n" if state.get("agent_message_count") else ""
            state["agent_message_count"] = int(state.get("agent_message_count") or 0) + 1
            state["last_agent_message"] = text
            return [{"type": "delta", "text": prefix + text}]
        if item_type == "reasoning":
            text = str(item.get("text") or "")
            if not text:
                return []
            prefix = "\n\n" if state.get("thought_emitted") else ""
            state["thought_emitted"] = True
            return [{"type": "thought", "text": prefix + text}]
        if item_type == "error":
            # 非致命提示（例如模型元数据缺失），不作为运行错误。
            message = str(item.get("message") or "").strip()
            if message:
                state.setdefault("warnings", []).append(message)
            return []
        if item_type in TOOL_ITEM_TYPES:
            events = self._tool_call_event(item, state)
            events.append(self._tool_result_event(item))
            return events
        return []

    @staticmethod
    def _tool_call_event(item: dict, state: dict) -> list[dict]:
        item_id = str(item.get("id") or "")
        started = state.setdefault("started_tool_ids", [])
        if item_id and item_id in started:
            return []
        if item_id:
            started.append(item_id)
        item_type = item.get("type")
        if item_type == "command_execution":
            name, tool_input = "command_execution", {"command": item.get("command") or ""}
        elif item_type == "mcp_tool_call":
            name = f"mcp__{item.get('server') or ''}__{item.get('tool') or ''}"
            arguments = item.get("arguments")
            tool_input = arguments if arguments is not None else {}
        elif item_type == "web_search":
            name, tool_input = "web_search", {"query": item.get("query") or ""}
            if item.get("action") is not None:
                tool_input["action"] = item.get("action")
        elif item_type == "file_change":
            name, tool_input = "file_change", {"changes": item.get("changes") or []}
        else:
            name = f"collab__{item.get('tool') or ''}"
            tool_input = {
                "prompt": item.get("prompt"),
                "receiver_thread_ids": item.get("receiver_thread_ids") or [],
            }
        return [{"type": "tool_call", "id": item_id, "name": name, "input": tool_input}]

    @staticmethod
    def _tool_result_event(item: dict) -> dict:
        item_type = item.get("type")
        status = str(item.get("status") or "")
        is_error = status in ("failed", "declined")
        if item_type == "command_execution":
            output = str(item.get("aggregated_output") or "")
            exit_code = item.get("exit_code")
            if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0:
                is_error = True
        elif item_type == "mcp_tool_call":
            error = item.get("error") if isinstance(item.get("error"), dict) else None
            result = item.get("result") if isinstance(item.get("result"), dict) else {}
            if error:
                is_error = True
                output = str(error.get("message") or "")
            else:
                texts = [
                    str(block.get("text") or "")
                    for block in (result.get("content") or [])
                    if isinstance(block, dict) and block.get("type") == "text"
                ]
                if texts:
                    output = "\n".join(texts)
                elif result.get("structured_content") is not None:
                    output = _dumps(result.get("structured_content"))
                elif result.get("content"):
                    output = _dumps(result.get("content"))
                else:
                    output = ""
        elif item_type == "web_search":
            results = item.get("results")
            output = _dumps(results) if results else str(item.get("query") or "")
        elif item_type == "file_change":
            lines = [
                f"{change.get('kind') or ''} {change.get('path') or ''}".strip()
                for change in (item.get("changes") or [])
                if isinstance(change, dict)
            ]
            output = "\n".join(lines)
        else:
            output = _dumps(item.get("agents_states") or {})
        return {"type": "tool_result", "id": str(item.get("id") or ""), "output": output, "is_error": is_error}

    @staticmethod
    def _handle_turn_completed(payload: dict, state: dict) -> list[dict]:
        events: list[dict] = []
        last_message = str(state.get("last_agent_message") or "")
        if last_message:
            events.append({"type": "message", "text": last_message})
        usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
        usage_event: dict[str, Any] = {}
        input_tokens = _int_or_none(usage.get("input_tokens"))
        if input_tokens is not None:
            usage_event["input_tokens"] = input_tokens
        output_tokens = _int_or_none(usage.get("output_tokens"))
        if output_tokens is not None:
            usage_event["output_tokens"] = output_tokens
        cached = _int_or_none(usage.get("cached_input_tokens"))
        if cached is not None:
            usage_event["cache_read_tokens"] = cached
        if usage_event:
            events.append({"type": "usage", **usage_event})
        return events
