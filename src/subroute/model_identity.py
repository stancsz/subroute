"""Carry an upstream model ID across LiteLLM protocol conversions in one request."""

from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
import json


@dataclass
class ProviderModel:
    name: str | None = None


current_model: ContextVar[ProviderModel | None] = ContextVar("subroute_provider_model", default=None)


def install_model_directory_metadata(get_plane):
    """Remove when native model listings use the upstream owner instead of a fixed 'openai'."""
    from litellm.proxy import utils

    original = utils.create_model_info_response
    if getattr(original, "_subroute_owner", False):
        return

    @wraps(original)
    def with_ownership(model_id, *args, **kwargs):
        row = original(model_id, *args, **kwargs)
        plane = get_plane()
        choice = next((choice for choice in plane.choices if choice.model_id == model_id), None)
        if choice is not None:
            row["provider"] = choice.provider
            row["owned_by"] = plane.catalog["owned_by"].get(model_id, "")
        return row

    with_ownership._subroute_owner = True
    utils.create_model_info_response = with_ownership


def field(value, key):
    return value.get(key) if isinstance(value, dict) else getattr(value, key, None)


def record_provider_model(name) -> None:
    identity = current_model.get()
    if identity is not None and isinstance(name, str) and name:
        identity.name = name


def restore_provider_model(event, name):
    if not name:
        return event
    if isinstance(event, (bytes, str)):
        # The native Messages adapter has already serialized message_start.
        raw = event.decode("utf-8") if isinstance(event, bytes) else event
        if "message_start" not in raw:
            return event
        lines = raw.splitlines(keepends=True)
        for index, line in enumerate(lines):
            if not line.startswith("data:"):
                continue
            try:
                parsed = json.loads(line[5:])
            except ValueError:
                continue
            if (isinstance(parsed, dict) and parsed.get("type") == "message_start"
                    and isinstance(parsed.get("message"), dict) and parsed["message"].get("model") != name):
                parsed["message"]["model"] = name
                ending = line[len(line.rstrip("\r\n")):]
                lines[index] = "data: " + json.dumps(parsed, ensure_ascii=False) + ending
                raw = "".join(lines)
                return raw.encode("utf-8") if isinstance(event, bytes) else raw
        return event
    for part in (event, field(event, "response"), field(event, "message")):
        if isinstance(part, dict) and "model" in part:
            part["model"] = name
        elif part is not None and getattr(part, "model", None) is not None:
            part.model = name
    return event


async def preserve_stream_identity(source):
    identity = current_model.get()
    pending = []
    try:
        async for event in source:
            name = identity.name if identity else None
            if identity and not name:
                kind = field(event, "type")
                if isinstance(event, (bytes, str)):
                    opening = b"message_start" in event if isinstance(event, bytes) else "message_start" in event
                else:
                    opening = kind in {"message_start", "response.created", "response.in_progress"}
                if opening and len(pending) < 2:
                    pending.append(event)
                    continue
            for opener in pending:
                yield restore_provider_model(opener, name)
            pending.clear()
            yield restore_provider_model(event, name)
        for opener in pending:
            yield restore_provider_model(opener, identity.name if identity else None)
    finally:
        close = getattr(source, "aclose", None)
        if close is not None:
            await close()
