from collections.abc import Generator
from typing import Any

from dify_plugin import Tool
from dify_plugin.entities.tool import ToolInvokeMessage
import json
import requests
from jsonpath_ng import parse

import logging
from dify_plugin.config.logger_format import plugin_logger_handler

from tools.stream_common import DifyChatflowStreamHandler, as_bool, parse_dify_sse_line

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
logger.addHandler(plugin_logger_handler)


class UniversalChatflowInvokerTool(Tool):
    def _invoke(self, tool_parameters: dict[str, Any]) -> Generator[ToolInvokeMessage]:
        logger.info(f"tool_parameters: {json.dumps(tool_parameters, ensure_ascii=False)}")
        if (
            not tool_parameters.get("url_base")
            or not tool_parameters.get("body_json")
            or not tool_parameters.get("json_path")
        ):
            logger.error("URL base, body JSON and JSON path are required")
            raise ValueError("URL base, body JSON and JSON path are required")

        if tool_parameters.get("header_json"):
            try:
                header_json = json.loads(tool_parameters.get("header_json"))
            except json.JSONDecodeError:
                logger.error("Header JSON is not a valid JSON string")
                raise ValueError("Header JSON is not a valid JSON string")
        else:
            header_json = {}

        try:
            body_json = json.loads(tool_parameters.get("body_json"))
        except json.JSONDecodeError:
            logger.error("Body JSON is not a valid JSON string")
            raise ValueError("Body JSON is not a valid JSON string")

        url = tool_parameters.get("url_base")
        json_path_expr = parse(tool_parameters.get("json_path"))
        header_json["Content-Type"] = "application/json"

        dify_handler = DifyChatflowStreamHandler(self)
        dify_handler.configure_memory(
            keep_conversation=False,
            save_key="",
            show_tool_trace=as_bool(tool_parameters.get("show_tool_trace"), default=False),
        )

        with requests.post(url, headers=header_json, json=body_json, stream=True, allow_redirects=True) as response:
            if response.status_code != 200:
                logger.error(f"Request failed with status code {response.status_code}: {response.text}")
                raise Exception(
                    f"Request failed with status code {response.status_code}: {response.text}"
                )

            for line in response.iter_lines():
                data = parse_dify_sse_line(line)
                if not data:
                    continue

                logger.debug(f"data: {json.dumps(data, ensure_ascii=False)}")

                if data.get("event"):
                    yield from dify_handler.process_event(data)
                    continue

                for match in json_path_expr.find(data):
                    yield self.create_stream_variable_message("stream_output", match.value)
