from collections.abc import Generator
from typing import Any

from dify_plugin import Tool
from dify_plugin.entities.tool import ToolInvokeMessage
import json

import logging
from dify_plugin.config.logger_format import plugin_logger_handler

from tools.stream_common import (
    DifyChatflowStreamHandler,
    resolve_chat_files,
    resolve_invoke_app_id,
    resolve_parent_conversation_id,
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
        if not user_id:
            logger.error("user_id is required")
            raise ValueError("user_id is required")

        keep_conversation = tool_parameters.get("keep_conversation", False)
        sub_conversation_id = ""
        save_key = ""
        parent_conversation_id = resolve_parent_conversation_id(self, tool_parameters)

        if keep_conversation:
            save_key = f"{parent_conversation_id}:{app_id}"
            logger.info(f"save_key: {save_key}")
            if self.session.storage.exist(save_key):
                sub_conversation_id = self.session.storage.get(save_key).decode("utf-8")
                logger.info(f"sub_conversation_id already exists: {save_key} === {sub_conversation_id}")
            else:
                logger.info(f"sub_conversation_id does not exist: {save_key} === {sub_conversation_id}")

        files = resolve_chat_files(tool_parameters)
        logger.info(
            f"user_id: {user_id}, parent_conversation_id: {parent_conversation_id}, "
            f"sub_conversation_id: {sub_conversation_id}, files: {len(files)}"
        )
        invoke_kwargs: dict[str, Any] = {
            "app_id": app_id,
            "query": tool_parameters.get("query"),
            "inputs": inputs,
            "response_mode": "streaming",
            "conversation_id": sub_conversation_id,
            "user": user_id,
        }
        if files:
            invoke_kwargs["files"] = files
        response = self.session.app.chat.invoke(**invoke_kwargs)

        handler = DifyChatflowStreamHandler(self)
        handler.configure_conversation(
            keep_conversation=keep_conversation,
            save_key=save_key,
            sub_conversation_id=sub_conversation_id,
        )

        for data in response:
            logger.debug(f"data: {json.dumps(data, ensure_ascii=False)}")
            yield from handler.process_event(data)
