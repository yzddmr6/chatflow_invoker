from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Generator
from typing import Any, Literal

from dify_plugin import Tool
from dify_plugin.entities.tool import ToolInvokeMessage

logger = logging.getLogger(__name__)

HISTORY_KEY_SUFFIX = ":history"
MAX_HISTORY_TURNS = 10
MemoryStrategy = Literal["history", "native"]


def is_valid_uuid(value: str) -> bool:
    try:
        uuid.UUID(str(value).strip())
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "y"}
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def resolve_user_id(tool_parameters: dict[str, Any]) -> str:
    user_id = tool_parameters.get("user_id") or tool_parameters.get("user") or ""
    return str(user_id).strip()


def resolve_parent_conversation_id(tool: Tool, tool_parameters: dict[str, Any]) -> str:
    conversation_id = tool_parameters.get("conversation_id")
    if conversation_id is not None and str(conversation_id).strip():
        return str(conversation_id).strip()
    return getattr(tool.session, "conversation_id", "") or ""


def build_memory_save_key(
    parent_conversation_id: str,
    user_id: str,
    target_key: str,
    *,
    strategy: MemoryStrategy,
) -> str:
    parent = parent_conversation_id.strip() or "_parent"
    user = user_id.strip() or "_user"
    base = f"{parent}:{user}:{target_key.strip()}"
    return base + HISTORY_KEY_SUFFIX if strategy == "history" else base


def normalize_invoke_user_id(user_id: str) -> str | None:
    """Plugin reverse invoke only accepts EndUser UUID as user."""
    value = (user_id or "").strip()
    if not value:
        return None
    if value.startswith("{{") and value.endswith("}}"):
        return None
    if is_valid_uuid(value):
        return value

    logger.warning(
        "user_id %r is not an EndUser UUID; omitting user for local reverse invoke.",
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

    logger.warning("conversation_id %r is not a valid UUID; omitting conversation_id", value)
    return None


def prepare_memory_state(
    tool: Tool,
    *,
    keep_conversation: Any,
    tool_parameters: dict[str, Any],
    target_key: str,
    strategy: MemoryStrategy,
) -> tuple[bool, str, str, str]:
    """
    Return keep_conversation, save_key, parent_conversation_id, cached_id.

    cached_id meaning:
    - native: sub_conversation_id for Service API
    - history: unused (empty string)
    """
    keep = as_bool(keep_conversation)
    parent_conversation_id = resolve_parent_conversation_id(tool, tool_parameters)
    if not keep:
        return False, "", parent_conversation_id, ""

    user_id = resolve_user_id(tool_parameters)
    save_key = build_memory_save_key(parent_conversation_id, user_id, target_key, strategy=strategy)

    if strategy == "history":
        turns = load_conversation_history(tool, save_key)
        logger.info("history cache key=%s, cached_turns=%s", save_key, len(turns))
        return keep, save_key, parent_conversation_id, ""

    cached_id = _load_storage_text(tool, save_key)
    if cached_id and not is_valid_uuid(cached_id):
        logger.warning("cached sub_conversation_id %r is invalid; clearing key=%s", cached_id, save_key)
        _delete_storage(tool, save_key)
        cached_id = ""

    logger.info(
        "conversation cache key=%s, cached_sub_conversation_id=%s",
        save_key,
        cached_id or "(empty)",
    )
    return keep, save_key, parent_conversation_id, cached_id


def _load_storage_text(tool: Tool, save_key: str) -> str:
    if not save_key or not tool.session.storage.exist(save_key):
        return ""
    return tool.session.storage.get(save_key).decode("utf-8")


def _delete_storage(tool: Tool, save_key: str) -> None:
    if not save_key or not tool.session.storage.exist(save_key):
        return
    try:
        tool.session.storage.delete(save_key)
    except Exception as e:
        logger.error("failed to delete storage key %s: %s", save_key, e)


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

    lines = ["以下是此前对话记录，请结合上下文回答当前问题。", ""]
    for turn in turns[-MAX_HISTORY_TURNS:]:
        lines.append(f"用户：{turn['user']}")
        lines.append(f"助手：{turn['assistant']}")
        lines.append("")
    lines.append(f"用户：{current_query}")
    return "\n".join(lines)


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
    """Invoke chat app via backwards invocation. Uses invoke() unless files are present."""
    from dify_plugin.core.entities.invocation import InvokeType
    from dify_plugin.invocations.app.chat import ChatAppInvocation

    chat = ChatAppInvocation(session)
    normalized_user = normalize_invoke_user_id(user_id or "")
    normalized_conversation_id = normalize_invoke_conversation_id(conversation_id)
    file_list = files or []

    if file_list:
        request: dict[str, Any] = {
            "app_id": app_id,
            "query": query,
            "inputs": inputs or {},
            "response_mode": "streaming",
            "files": file_list,
        }
        if normalized_user:
            request["user"] = normalized_user
        if normalized_conversation_id:
            request["conversation_id"] = normalized_conversation_id
        logger.info("local chat invoke request: %s", json.dumps(request, ensure_ascii=False))
        return chat._backwards_invoke(InvokeType.App, dict, request)

    logger.info(
        "local chat invoke: app_id=%s, conversation_id=%s, has_user=%s",
        app_id,
        normalized_conversation_id,
        bool(normalized_user),
    )
    return chat.invoke(
        app_id=app_id,
        query=query,
        inputs=inputs or {},
        response_mode="streaming",
        conversation_id=normalized_conversation_id,
        user=normalized_user,
    )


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


TRACE_TOOL_NODE_TYPES = frozenset({"tool", "agent"})


def _event_payload(data: dict[str, Any]) -> dict[str, Any]:
    inner = data.get("data")
    return inner if isinstance(inner, dict) else data


def _parse_trace_json(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (dict, list, int, float, bool)):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text
    return value


def _json_line(record: dict[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=False) + "\n"


def extract_agent_thought_tool_json(
    data: dict[str, Any],
    *,
    seen: set[str],
    thought_tools: dict[str, str],
) -> str:
    thought_id = str(data.get("id") or "")
    tool = str(data.get("tool") or "").strip()
    if tool and thought_id:
        thought_tools[thought_id] = tool
    effective_tool = tool or thought_tools.get(thought_id, "")

    chunks: list[str] = []

    if effective_tool:
        tool_input = data.get("tool_input")
        if tool_input is not None and str(tool_input).strip():
            dedupe_key = f"{thought_id}:call:{effective_tool}:{tool_input}"
            if dedupe_key not in seen:
                seen.add(dedupe_key)
                record: dict[str, Any] = {"tool": effective_tool}
                parsed_input = _parse_trace_json(tool_input)
                if parsed_input is not None:
                    record["input"] = parsed_input
                chunks.append(_json_line(record))

        observation = data.get("observation")
        if observation is not None and str(observation).strip():
            dedupe_key = f"{thought_id}:result:{effective_tool}:{observation}"
            if dedupe_key not in seen:
                seen.add(dedupe_key)
                record = {"tool": effective_tool}
                parsed_output = _parse_trace_json(observation)
                if parsed_output is not None:
                    record["output"] = parsed_output
                chunks.append(_json_line(record))

    return "".join(chunks)


def extract_agent_log_tool_json(data: dict[str, Any], *, seen: set[str]) -> str:
    payload = _event_payload(data)
    log_id = str(payload.get("id") or "")
    inner = payload.get("data")
    if not isinstance(inner, dict):
        return ""

    tool = inner.get("tool") or inner.get("action")
    if not tool:
        return ""

    tool_name = str(tool).strip()
    if not tool_name:
        return ""

    tool_input = inner.get("tool_input") if inner.get("tool_input") is not None else inner.get("action_input")
    observation = inner.get("observation")
    if tool_input is None and observation is None:
        return ""

    dedupe_key = f"{log_id}:{tool_name}:{tool_input}:{observation}"
    if dedupe_key in seen:
        return ""
    seen.add(dedupe_key)

    record: dict[str, Any] = {"tool": tool_name}
    parsed_input = _parse_trace_json(tool_input)
    if parsed_input is not None:
        record["input"] = parsed_input
    parsed_output = _parse_trace_json(observation)
    if parsed_output is not None:
        record["output"] = parsed_output
    return _json_line(record)


def extract_node_started_tool_json(data: dict[str, Any], *, seen: set[str]) -> str:
    payload = _event_payload(data)
    node_type = str(payload.get("node_type") or "").strip().lower()
    if node_type not in TRACE_TOOL_NODE_TYPES:
        return ""

    inputs = payload.get("inputs")
    if not inputs:
        return ""

    node_key = str(payload.get("id") or payload.get("node_id") or "")
    if not node_key or f"start:{node_key}" in seen:
        return ""
    seen.add(f"start:{node_key}")

    record: dict[str, Any] = {
        "node_type": node_type,
        "event": "started",
        "title": str(payload.get("title") or node_type).strip(),
        "inputs": _parse_trace_json(inputs),
    }
    return _json_line(record)


def extract_node_finished_tool_json(data: dict[str, Any], *, seen: set[str]) -> str:
    payload = _event_payload(data)
    node_type = str(payload.get("node_type") or "").strip().lower()
    if node_type not in TRACE_TOOL_NODE_TYPES:
        return ""

    outputs = payload.get("outputs")
    error = payload.get("error")
    if not outputs and not error:
        return ""

    node_key = str(payload.get("id") or payload.get("node_id") or "")
    if not node_key or f"finish:{node_key}" in seen:
        return ""
    seen.add(f"finish:{node_key}")

    record: dict[str, Any] = {
        "node_type": node_type,
        "event": "finished",
        "title": str(payload.get("title") or node_type).strip(),
    }
    status = str(payload.get("status") or "").strip()
    if status:
        record["status"] = status
    parsed_outputs = _parse_trace_json(outputs)
    if parsed_outputs is not None:
        record["outputs"] = parsed_outputs
    parsed_error = _parse_trace_json(error)
    if parsed_error is not None:
        record["error"] = parsed_error
    return _json_line(record)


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
    """Resolve target app; manual app_id takes precedence over selected_app."""
    manual_app_id = tool_parameters.get("app_id")
    if isinstance(manual_app_id, str):
        manual_app_id = manual_app_id.strip()
        if manual_app_id:
            return manual_app_id

    selected_app_id = resolve_app_id(tool_parameters.get("selected_app"))
    if selected_app_id:
        return selected_app_id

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
    """Handle Dify chat-messages SSE events; stream answer to stream_output and tool path to tool_trace."""

    def __init__(self, tool: Tool) -> None:
        self._tool = tool
        self.retriever_emitted = False
        self.memory_mode: Literal["none", "history", "native"] = "none"
        self.save_key = ""
        self.invoked_conversation_id = ""
        self._persisted_conversation_id = ""
        self._current_query = ""
        self._assistant_chunks: list[str] = []
        self._history_persisted = False
        self.show_tool_trace = False
        self._trace_seen: set[str] = set()
        self._thought_tools: dict[str, str] = {}

    def configure_memory(
        self,
        *,
        keep_conversation: bool,
        save_key: str,
        strategy: MemoryStrategy | Literal["none"] = "none",
        current_query: str = "",
        invoked_conversation_id: str = "",
        show_tool_trace: bool = False,
    ) -> None:
        if keep_conversation and strategy in ("history", "native"):
            self.memory_mode = strategy
        else:
            self.memory_mode = "none"

        self.save_key = save_key
        self.invoked_conversation_id = invoked_conversation_id if strategy == "native" else ""
        self._current_query = current_query if strategy == "history" else ""
        self._persisted_conversation_id = ""
        self._assistant_chunks = []
        self._history_persisted = False
        self.retriever_emitted = False
        self.show_tool_trace = show_tool_trace
        self._trace_seen = set()
        self._thought_tools = {}

    def _emit_tool_trace(self, text: str) -> Generator[ToolInvokeMessage]:
        if not self.show_tool_trace or not text:
            return
        yield self._tool.create_stream_variable_message("tool_trace", text)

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
            logger.error("Error saving sub_conversation_id: %s", e)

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

        if event == "agent_thought":
            trace = extract_agent_thought_tool_json(
                data, seen=self._trace_seen, thought_tools=self._thought_tools
            )
            yield from self._emit_tool_trace(trace)

        elif event == "agent_log":
            trace = extract_agent_log_tool_json(data, seen=self._trace_seen)
            yield from self._emit_tool_trace(trace)

        elif event == "node_started":
            trace = extract_node_started_tool_json(data, seen=self._trace_seen)
            yield from self._emit_tool_trace(trace)

        elif event == "node_finished":
            trace = extract_node_finished_tool_json(data, seen=self._trace_seen)
            yield from self._emit_tool_trace(trace)

        elif event in ("agent_message", "message"):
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
            logger.error("Error: %s", message)
            raise Exception(message)
