from collections.abc import Generator
from typing import Any

from dify_plugin import Tool
from dify_plugin.entities.tool import ToolInvokeMessage
import json

import logging
from dify_plugin.config.logger_format import plugin_logger_handler

from tools.stream_common import (
    DifyChatflowStreamHandler,
    as_bool,
    build_query_with_history,
    invoke_local_chat_app,
    load_conversation_history,
    prepare_memory_state,
    resolve_chat_files,
    resolve_invoke_app_id,
    resolve_user_id,
)

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
logger.addHandler(plugin_logger_handler)


class LocalChatflowInvokerTool(Tool):
    def _invoke(self, tool_parameters: dict[str, Any]) -> Generator[ToolInvokeMessage]:
        logger.info(f"tool_parameters: {json.dumps(tool_parameters, ensure_ascii=False)}")

        app_id = resolve_invoke_app_id(tool_parameters)
        if not app_id:
            logger.error("Either selected_app or app_id is required")
            raise ValueError("Either selected_app or app_id is required")
        if not tool_parameters.get("query"):
            logger.error("Query is required")
            raise ValueError("Query is required")

        if tool_parameters.get("inputs_json"):
            try:
                inputs = json.loads(tool_parameters.get("inputs_json"))
            except json.JSONDecodeError:
                logger.error("Inputs JSON is not a valid JSON string")
                raise ValueError("Inputs JSON is not a valid JSON string")
        else:
            inputs = {}

        user_id = resolve_user_id(tool_parameters)
        current_query = str(tool_parameters.get("query"))
        keep_conversation, history_save_key, parent_conversation_id, _ = prepare_memory_state(
            self,
            keep_conversation=tool_parameters.get("keep_conversation", False),
            tool_parameters=tool_parameters,
            target_key=app_id,
            strategy="history",
        )
        files = resolve_chat_files(tool_parameters)
        invoke_query = current_query

        if keep_conversation and history_save_key:
            history = load_conversation_history(self, history_save_key)
            invoke_query = build_query_with_history(current_query, history)
            logger.info(
                "history memory enabled: parent_conversation_id=%s, history_turns=%s, invoke_query_len=%s",
                parent_conversation_id,
                len(history),
                len(invoke_query),
            )
        else:
            logger.info(
                "user_id: %s, parent_conversation_id: %s, files: %s",
                user_id,
                parent_conversation_id,
                len(files),
            )

        handler = DifyChatflowStreamHandler(self)
        handler.configure_memory(
            keep_conversation=keep_conversation,
            save_key=history_save_key,
            strategy="history",
            current_query=current_query,
            show_tool_trace=as_bool(tool_parameters.get("show_tool_trace"), default=False),
        )

        response = invoke_local_chat_app(
            self.session,
            app_id=app_id,
            query=invoke_query,
            inputs=inputs,
            user_id=user_id,
            conversation_id=None,
            files=files,
        )
        for data in response:
            logger.debug(f"data: {json.dumps(data, ensure_ascii=False)}")
            yield from handler.process_event(data)
