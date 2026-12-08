from plugin_system.base import TaskNexusPlugin

from .provider import SERVICE_NAME, CodexProvider

PLUGIN_ID = "ai_codex"


class AiCodexPlugin(TaskNexusPlugin):
    plugin_id = PLUGIN_ID
    name = "AI Agent：Codex CLI"
    version = "1.0.0"
    description = "为 AI 底座插件提供 OpenAI Codex CLI 适配：命令构造、JSONL 事件解析与原生续聊。"

    def get_services(self) -> dict:
        return {SERVICE_NAME: CodexProvider()}
