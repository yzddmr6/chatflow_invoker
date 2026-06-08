from __future__ import annotations

import json
import logging
from collections.abc import Generator
from typing import Any

from dify_plugin import Tool
from dify_plugin.entities.tool import ToolInvokeMessage

logger = logging.getLogger(__name__)


def extract_retriever_resources(data: dict[str, Any]) -> list[Any]:
    resources = data.get("retriever_resources")
    if resources and isinstance(resources, list):
        return resources

    metadata = data.get("metadata")
    if not isinstance(metadata, dict):
        return []

    resources = metadata.get("retriever_resources")
    if resources and isinstance(resources, list):
        return resources

    usage = metadata.get("usage")
    if isinstance(usage, dict):
        resources = usage.get("retriever_resources")
        if resources and isinstance(resources, list):
            return resources
    return []


def format_citations_for_stream(resources: list[Any]) -> str:
    if not resources:
        return ""

    seen_documents: set[str] = set()
    doc_lines: list[str] = []
    for item in resources:
        if not isinstance(item, dict):
            continue
        doc_key = str(item.get("document_id") or item.get("document_name") or "")
        if not doc_key or doc_key in seen_documents:
            continue
        seen_documents.add(doc_key)
        doc_name = item.get("document_name") or item.get("dataset_name") or "未知来源"
        doc_lines.append(f"\n📄 {doc_name}")

    if not doc_lines:
        return ""

    return "\n\n---\n\n**引用**" + "".join(doc_lines) + "\n"


def resolve_user_id(tool_parameters: dict[str, Any]) -> str:
    user_id = tool_parameters.get("user_id") or tool_parameters.get("user") or ""
    return str(user_id).strip()


def resolve_parent_conversation_id(tool: Tool, tool_parameters: dict[str, Any]) -> str:
    conversation_id = tool_parameters.get("conversation_id")
    if conversation_id is not None and str(conversation_id).strip():
        return str(conversation_id).strip()
    return getattr(tool.session, "conversation_id", "") or ""


def infer_file_type(mime_type: str, explicit_type: str | None = None) -> str:
    if explicit_type:
        return explicit_type
    if mime_type.startswith("image/"):
        return "image"
    if mime_type.startswith("audio/"):
        return "audio"
    if mime_type.startswith("video/"):
        return "video"
    return "document"


def file_item_to_chat_payload(item: Any) -> dict[str, Any] | None:
    """Convert a Dify plugin file parameter to chat-messages files payload."""
    if item is None:
        return None

    if isinstance(item, dict):
        data = item
    elif hasattr(item, "model_dump"):
        data = item.model_dump()
    else:
        fields = (
            "type",
            "transfer_method",
            "related_id",
            "id",
            "upload_file_id",
            "remote_url",
            "url",
            "mime_type",
        )
        data = {
            field: getattr(item, field)
            for field in fields
            if hasattr(item, field) and getattr(item, field) is not None
        }
        if not data:
            return None

    transfer_method = str(data.get("transfer_method") or "local_file")
    file_type = infer_file_type(
        str(data.get("mime_type") or ""),
        str(data.get("type")) if data.get("type") else None,
    )

    if transfer_method == "remote_url":
        url = data.get("url") or data.get("remote_url")
        if not url:
            return None
        return {
            "type": file_type,
            "transfer_method": "remote_url",
            "url": str(url),
        }

    upload_file_id = data.get("upload_file_id") or data.get("related_id") or data.get("id")
    if not upload_file_id:
        return None

    payload: dict[str, Any] = {
        "type": file_type,
        "transfer_method": transfer_method,
        "upload_file_id": str(upload_file_id),
    }
    if transfer_method not in ("local_file", "tool_file"):
        payload["transfer_method"] = "local_file"
    return payload


def resolve_chat_files(tool_parameters: dict[str, Any], param_name: str = "files") -> list[dict[str, Any]]:
    raw = tool_parameters.get(param_name)
    if not raw:
        return []

    items = raw if isinstance(raw, list) else [raw]
    files: list[dict[str, Any]] = []
    for item in items:
        payload = file_item_to_chat_payload(item)
        if payload:
            files.append(payload)
    return files


def resolve_app_id(raw: Any) -> str:
    """Normalize app-selector value or legacy mixed app_id payloads to a UUID string."""
    if raw is None:
        return ""
    if isinstance(raw, str):
        value = raw.strip()
        if value.startswith("{"):
            try:
                return resolve_app_id(json.loads(value))
            except json.JSONDecodeError:
                return value
        return value
    if isinstance(raw, dict):
        app_id = raw.get("app_id")
        if app_id:
            return str(app_id).strip()
        if "value" in raw:
            return resolve_app_id(raw["value"])
    return str(raw).strip()


def resolve_invoke_app_id(tool_parameters: dict[str, Any]) -> str:
    """
    Resolve target app from manual app_id string and/or selected_app app-selector.
    Manual app_id takes precedence when both are provided.
    """
    manual_app_id = tool_parameters.get("app_id")
    if isinstance(manual_app_id, str):
        manual_app_id = manual_app_id.strip()
        if manual_app_id:
            return manual_app_id

    selected_app_id = resolve_app_id(tool_parameters.get("selected_app"))
    if selected_app_id:
        return selected_app_id

    # Backward compatibility: app_id may still be passed as app-selector object.
    if manual_app_id is not None and not isinstance(manual_app_id, str):
        return resolve_app_id(manual_app_id)

    return ""


def parse_dify_sse_line(line: str | bytes) -> dict[str, Any] | None:
    if isinstance(line, bytes):
        line = line.decode("utf-8")

    line = line.strip()
    if not line:
        return None

    json_content: str | None = None
    if line.startswith("data: "):
        json_content = line[6:]
    elif line.startswith("data:"):
        json_content = line[5:].strip()
    else:
        prefix_index = line.find("data:")
        if prefix_index != -1:
            json_content = line[prefix_index + 5 :].strip()

    if not json_content:
        return None

    try:
        data = json.loads(json_content)
    except json.JSONDecodeError:
        return None

    return data if isinstance(data, dict) else None


class DifyChatflowStreamHandler:
    """Handle Dify chat-messages SSE events and yield stream_output + citations."""

    def __init__(self, tool: Tool) -> None:
        self._tool = tool
        self.retriever_emitted = False
        self.sub_conversation_id = ""
        self.keep_conversation = False
        self.save_key = ""

    def configure_conversation(
        self,
        *,
        keep_conversation: bool,
        save_key: str,
        sub_conversation_id: str = "",
    ) -> None:
        self.keep_conversation = keep_conversation
        self.save_key = save_key
        self.sub_conversation_id = sub_conversation_id
        self.retriever_emitted = False

    def process_event(self, data: dict[str, Any]) -> Generator[ToolInvokeMessage]:
        event = data.get("event")

        if event == "workflow_started":
            if self.sub_conversation_id == "" and self.keep_conversation and self.save_key:
                self.sub_conversation_id = data.get("conversation_id", "")
                logger.info(f"find sub_conversation_id: {self.sub_conversation_id}")
                try:
                    self._tool.session.storage.set(
                        self.save_key,
                        self.sub_conversation_id.encode("utf-8"),
                    )
                    logger.info(
                        f"saving sub_conversation_id: {self.save_key} === {self.sub_conversation_id}"
                    )
                except Exception as e:
                    logger.error(f"Error saving sub_conversation_id: {e}")

        elif event in ("agent_message", "message"):
            content = data.get("answer", "")
            if content:
                yield self._tool.create_stream_variable_message("stream_output", content)

        elif event == "message_end":
            if not self.retriever_emitted:
                resources = extract_retriever_resources(data)
                if resources:
                    self.retriever_emitted = True
                    citation_text = format_citations_for_stream(resources)
                    if citation_text:
                        yield self._tool.create_stream_variable_message("stream_output", citation_text)
                    yield self._tool.create_variable_message("retriever_resources", resources)

        elif event == "error":
            message = data.get("message", "Unknown error")
            logger.error(f"Error: {message}")
            raise Exception(message)
