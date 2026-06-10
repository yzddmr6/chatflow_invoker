from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Generator
from typing import Any

from dify_plugin import Tool
from dify_plugin.entities.tool import ToolInvokeMessage

logger = logging.getLogger(__name__)


def is_valid_uuid(value: str) -> bool:
    try:
        uuid.UUID(str(value).strip())
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def is_unresolved_template(value: str) -> bool:
    stripped = value.strip()
    return stripped.startswith("{{") and stripped.endswith("}}")


def normalize_invoke_user_id(user_id: str) -> str | None:
    """
    Plugin reverse invoke looks up EndUser by internal UUID.
    sys.user_id is often a session/external id string and must not be passed as user.
    """
    value = (user_id or "").strip()
    if not value or is_unresolved_template(value):
        return None
    if is_valid_uuid(value):
        return value

    logger.warning(
        "user_id %r is not an EndUser UUID; omitting user so Dify creates a default end user "
        "for the target app. For per-user isolation on remote APIs, use remote_chatflow_invoker.",
        value,
    )
    return None


def normalize_invoke_conversation_id(conversation_id: str | None) -> str | None:
    if conversation_id is None:
        return None
    value = str(conversation_id).strip()
    if not value:
        return None
    if is_valid_uuid(value):
        return value

    logger.warning("conversation_id %r is not a valid UUID; starting a new sub-conversation", value)
    return None


def clear_sub_conversation_cache(tool: Tool, save_key: str) -> None:
    if not save_key or not tool.session.storage.exist(save_key):
        return
    try:
        tool.session.storage.delete(save_key)
        logger.info("cleared cached sub_conversation_id for key=%s", save_key)
    except Exception as e:
        logger.error("failed to clear sub_conversation_id cache: %s", e)


def invoke_local_chat_app(
    session: Any,
    *,
    app_id: str,
    query: str,
    inputs: dict[str, Any] | None = None,
    user_id: str | None = None,
    conversation_id: str | None = None,
    files: list[dict[str, Any]] | None = None,
) -> Generator[dict[str, Any], None, None]:
    """Invoke a chat/advanced-chat app via plugin backwards invocation (supports files)."""
    from dify_plugin.core.entities.invocation import InvokeType
    from dify_plugin.invocations.app.chat import ChatAppInvocation

    request: dict[str, Any] = {
        "app_id": app_id,
        "query": query,
        "inputs": inputs or {},
        "response_mode": "streaming",
        "files": files or [],
    }

    normalized_user = normalize_invoke_user_id(user_id or "")
    if normalized_user:
        request["user"] = normalized_user

    normalized_conversation_id = normalize_invoke_conversation_id(conversation_id)
    if normalized_conversation_id:
        request["conversation_id"] = normalized_conversation_id

    logger.info("local chat invoke request: %s", json.dumps(request, ensure_ascii=False))
    chat = ChatAppInvocation(session)
    return chat._backwards_invoke(InvokeType.App, dict, request)


HISTORY_KEY_SUFFIX = ":history"
MAX_HISTORY_TURNS = 10


def build_history_save_key(
    parent_conversation_id: str,
    user_id: str,
    target_key: str,
) -> str:
    return build_conversation_save_key(parent_conversation_id, user_id, target_key) + HISTORY_KEY_SUFFIX


def load_conversation_history(tool: Tool, save_key: str) -> list[dict[str, str]]:
    if not save_key or not tool.session.storage.exist(save_key):
        return []
    try:
        raw = tool.session.storage.get(save_key).decode("utf-8")
        data = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        logger.warning("invalid history cache %s: %s", save_key, e)
        return []

    turns = data.get("turns") if isinstance(data, dict) else None
    if not isinstance(turns, list):
        return []

    normalized: list[dict[str, str]] = []
    for turn in turns:
        if not isinstance(turn, dict):
            continue
        user_text = str(turn.get("user") or "").strip()
        assistant_text = str(turn.get("assistant") or "").strip()
        if user_text and assistant_text:
            normalized.append({"user": user_text, "assistant": assistant_text})
    return normalized


def append_conversation_history(
    tool: Tool,
    save_key: str,
    *,
    user_message: str,
    assistant_message: str,
) -> None:
    if not save_key:
        return

    user_message = user_message.strip()
    assistant_message = assistant_message.strip()
    if not user_message or not assistant_message:
        return

    turns = load_conversation_history(tool, save_key)
    turns.append({"user": user_message, "assistant": assistant_message})
    if len(turns) > MAX_HISTORY_TURNS:
        turns = turns[-MAX_HISTORY_TURNS:]

    try:
        tool.session.storage.set(
            save_key,
            json.dumps({"turns": turns}, ensure_ascii=False).encode("utf-8"),
        )
        logger.info("saved conversation history: key=%s, turns=%s", save_key, len(turns))
    except Exception as e:
        logger.error("failed to save conversation history: %s", e)


def build_query_with_history(current_query: str, turns: list[dict[str, str]]) -> str:
    if not turns:
        return current_query

    lines = [
        "以下是此前对话记录，请结合上下文回答当前问题。",
        "",
    ]
    for turn in turns[-MAX_HISTORY_TURNS:]:
        lines.append(f"用户：{turn['user']}")
        lines.append(f"助手：{turn['assistant']}")
        lines.append("")
    lines.append(f"用户：{current_query}")
    return "\n".join(lines)


def prepare_history_state(
    tool: Tool,
    *,
    keep_conversation: Any,
    tool_parameters: dict[str, Any],
    target_key: str,
) -> tuple[bool, str, str]:
    """Return keep_conversation, history_save_key, parent_conversation_id."""
    keep = as_bool(keep_conversation)
    parent_conversation_id = resolve_parent_conversation_id(tool, tool_parameters)
    user_id = resolve_user_id(tool_parameters)
    history_save_key = ""

    if keep:
        history_save_key = build_history_save_key(parent_conversation_id, user_id, target_key)
        turns = load_conversation_history(tool, history_save_key)
        logger.info(
            "history cache key=%s, cached_turns=%s",
            history_save_key,
            len(turns),
        )

    return keep, history_save_key, parent_conversation_id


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


def as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "y"}
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def resolve_parent_conversation_id(tool: Tool, tool_parameters: dict[str, Any]) -> str:
    conversation_id = tool_parameters.get("conversation_id")
    if conversation_id is not None and str(conversation_id).strip():
        return str(conversation_id).strip()
    return getattr(tool.session, "conversation_id", "") or ""


def build_conversation_save_key(
    parent_conversation_id: str,
    user_id: str,
    target_key: str,
) -> str:
    parent = parent_conversation_id.strip() or "_parent"
    user = user_id.strip() or "_user"
    return f"{parent}:{user}:{target_key.strip()}"


def load_sub_conversation_id(tool: Tool, save_key: str) -> str:
    if not save_key or not tool.session.storage.exist(save_key):
        return ""
    return tool.session.storage.get(save_key).decode("utf-8")


def prepare_conversation_state(
    tool: Tool,
    *,
    keep_conversation: Any,
    tool_parameters: dict[str, Any],
    target_key: str,
) -> tuple[bool, str, str, str]:
    """Return keep_conversation, save_key, sub_conversation_id, parent_conversation_id."""
    keep = as_bool(keep_conversation)
    parent_conversation_id = resolve_parent_conversation_id(tool, tool_parameters)
    user_id = resolve_user_id(tool_parameters)
    save_key = ""
    sub_conversation_id = ""

    if keep:
        save_key = build_conversation_save_key(parent_conversation_id, user_id, target_key)
        sub_conversation_id = load_sub_conversation_id(tool, save_key)
        if sub_conversation_id and not is_valid_uuid(sub_conversation_id):
            logger.warning(
                "cached sub_conversation_id %r is invalid; clearing cache key=%s",
                sub_conversation_id,
                save_key,
            )
            clear_sub_conversation_cache(tool, save_key)
            sub_conversation_id = ""
        logger.info(
            "conversation cache key=%s, cached_sub_conversation_id=%s",
            save_key,
            sub_conversation_id or "(empty)",
        )

    return keep, save_key, sub_conversation_id, parent_conversation_id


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
        self.memory_mode = "none"
        self.save_key = ""
        self.invoked_conversation_id = ""
        self._persisted_conversation_id = ""
        self._current_query = ""
        self._assistant_chunks: list[str] = []
        self._history_persisted = False

    def configure_conversation(
        self,
        *,
        keep_conversation: bool,
        save_key: str,
        invoked_conversation_id: str = "",
    ) -> None:
        """Native conversation_id memory (for Service API / remote invoker)."""
        self.memory_mode = "native" if keep_conversation else "none"
        self.save_key = save_key
        self.invoked_conversation_id = invoked_conversation_id or ""
        self._persisted_conversation_id = ""
        self._current_query = ""
        self._assistant_chunks = []
        self._history_persisted = False
        self.retriever_emitted = False

    def configure_history(
        self,
        *,
        keep_conversation: bool,
        history_save_key: str,
        current_query: str,
    ) -> None:
        """Plugin-storage history memory (for local backwards invoke)."""
        self.memory_mode = "history" if keep_conversation else "none"
        self.save_key = history_save_key
        self.invoked_conversation_id = ""
        self._persisted_conversation_id = ""
        self._current_query = current_query
        self._assistant_chunks = []
        self._history_persisted = False
        self.retriever_emitted = False

    def _persist_sub_conversation_id(self, conversation_id: Any) -> None:
        if self.memory_mode != "native" or not self.save_key or self.invoked_conversation_id:
            return

        value = str(conversation_id or "").strip()
        if not value or value == self._persisted_conversation_id:
            return

        self._persisted_conversation_id = value
        try:
            self._tool.session.storage.set(self.save_key, value.encode("utf-8"))
            logger.info("saved sub_conversation_id: %s === %s", self.save_key, value)
        except Exception as e:
            logger.error(f"Error saving sub_conversation_id: {e}")

    def _persist_history_turn(self) -> None:
        if self.memory_mode != "history" or not self.save_key or self._history_persisted:
            return

        assistant_message = "".join(self._assistant_chunks).strip()
        if not self._current_query or not assistant_message:
            return

        self._history_persisted = True
        append_conversation_history(
            self._tool,
            self.save_key,
            user_message=self._current_query,
            assistant_message=assistant_message,
        )

    def process_event(self, data: dict[str, Any]) -> Generator[ToolInvokeMessage]:
        event = data.get("event")

        if event == "message_end":
            self._persist_sub_conversation_id(data.get("conversation_id"))

        if event in ("agent_message", "message"):
            content = data.get("answer", "")
            if content:
                if self.memory_mode == "history":
                    self._assistant_chunks.append(content)
                yield self._tool.create_stream_variable_message("stream_output", content)

        elif event == "message_end":
            self._persist_history_turn()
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
