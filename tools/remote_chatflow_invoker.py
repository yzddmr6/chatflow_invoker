from collections.abc import Generator
from typing import Any

from dify_plugin import Tool
from dify_plugin.entities.tool import ToolInvokeMessage
import json
import requests

import logging
from dify_plugin.config.logger_format import plugin_logger_handler

from tools.stream_common import (
    DifyChatflowStreamHandler,
    as_bool,
    parse_dify_sse_line,
    prepare_memory_state,
    resolve_chat_files,
    resolve_user_id,
)

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
logger.addHandler(plugin_logger_handler)


class RemoteChatflowInvokerTool(Tool):
    def _invoke(self, tool_parameters: dict[str, Any]) -> Generator[ToolInvokeMessage]:
        logger.info(f"tool_parameters: {json.dumps(tool_parameters, ensure_ascii=False)}")
        if not tool_parameters.get("url_base") or not tool_parameters.get("api_key") or not tool_parameters.get("query"):
            logger.error("URL base, API key and query are required")
            raise ValueError("URL base, API key and query are required")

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

        url = tool_parameters.get("url_base")
        keep_conversation, save_key, parent_conversation_id, sub_conversation_id = prepare_memory_state(
            self,
            keep_conversation=tool_parameters.get("keep_conversation", False),
            tool_parameters=tool_parameters,
            target_key=str(url),
            strategy="native",
        )

        files = resolve_chat_files(tool_parameters)
        logger.info(
            f"user_id: {user_id}, parent_conversation_id: {parent_conversation_id}, "
            f"sub_conversation_id: {sub_conversation_id}, files: {len(files)}"
        )

        headers = {
            "Authorization": f"Bearer {tool_parameters.get('api_key')}",
            "Content-Type": "application/json",
        }
        payload = {
            "query": tool_parameters.get("query"),
            "inputs": inputs,
            "response_mode": "streaming",
            "conversation_id": sub_conversation_id,
            "user": user_id,
        }
        if files:
            payload["files"] = files

        handler = DifyChatflowStreamHandler(self)
        handler.configure_memory(
            keep_conversation=keep_conversation,
            save_key=save_key,
            strategy="native",
            invoked_conversation_id=sub_conversation_id,
            show_tool_trace=as_bool(tool_parameters.get("show_tool_trace"), default=False),
        )

        with requests.post(url, headers=headers, json=payload, stream=True) as response:
            if response.status_code != 200:
                raise Exception(
                    f"Request failed with status code {response.status_code}: {response.text}"
                )

            for line in response.iter_lines():
                data = parse_dify_sse_line(line)
                if not data:
                    continue
                logger.debug(f"data: {json.dumps(data, ensure_ascii=False)}")
                yield from handler.process_event(data)
