"""Local control plane and request-time model alias resolution."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import tempfile
import threading
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

import yaml
from fastapi import Depends, HTTPException, Request
from litellm.constants import RETURN_RAW_MODEL_NAME_METADATA_KEY
from litellm.integrations.custom_logger import CustomLogger
from litellm.llms.custom_llm import CustomLLMError
from litellm.litellm_core_utils.core_helpers import get_or_create_metadata_bucket, get_metadata_variable_name_from_kwargs
from litellm.proxy.proxy_server import app, user_api_key_auth
from subroute.model_identity import (ProviderModel, current_model, field, install_model_directory_metadata, preserve_stream_identity,
                                     record_provider_model, restore_provider_model)
from subroute.ui_control import register_ui_routes
from pydantic import BaseModel, ValidationError


VIRTUAL_ALIASES = frozenset({"default", "auto"})
DEFAULT_TARGET_MODEL = "gpt-6-luna"
SUBSCRIPTIONS = {
    "openai": ("openai-subscription", "OpenAI", "codex-subscription"),
    "gemini": ("gemini-subscription", "Antigravity", "antigravity"),
}
# Read only when migrating previously saved state.
LEGACY_SELECTIONS = {
    "codex-luna": "gpt-6-luna", "codex-reserve": "gpt-6-luna",
    "codex-gpt-6.1-terra": "gpt-6.1-terra", "minimax": "MiniMax-M3",
    "minimax-flash-direct": "MiniMax-M3.1-Flash", "minimax-tts": "speech-2.6-hd",
    "openrouter": "minimax/minimax-m3.1-flash", "openrouter-flash": "minimax/minimax-m3.1-flash",
    "minimax-flash": "minimax/minimax-m3.1-flash", "freetoken": "local-model", "desktop": "qwen2.5-coder",
    "gemini-subscription": "gemini-3.8-flash-high", "gemini-subscription-argon": "gemini-4-argon-high",
    "gemini-subscription-3.7-flash": "gemini-3.7-flash-high", "gemini-subscription-3.6-flash": "gemini-3.6-flash-high",
    "gemini-subscription-pro": "gemini-3.1-pro-high", "antigravity-claude-opus-5-5": "claude-opus-5-5-medium",
    "antigravity-claude-sonnet-5-5": "claude-sonnet-5-5-medium",
}
FALLBACK_CALL_TYPES = frozenset({
    "completion", "acompletion", "responses", "aresponses",
    "anthropic_messages", "aanthropic_messages",
})
MEDIA_CONTENT_TYPES = frozenset({
    "image", "image_url", "input_image", "audio", "audio_url", "input_audio",
    "video", "video_url", "input_video", "file", "input_file",
})
MINIMAX_FLASH_PROVIDER_MODEL = "openrouter/minimax/minimax-m3.1-flash"
MINIMAX_FLASH_DIRECT_PROVIDER_MODEL = "minimax/MiniMax-M3.1-Flash"
MEDIA_CONTENT_KEYS = frozenset({
    "image_url", "input_image", "audio_url", "input_audio", "video_url",
    "input_video", "file_id", "file_data",
})
ROOT = Path(__file__).resolve().parents[3]
logger = logging.getLogger(__name__)


def _fallback_eligible(data: dict[str, Any], call_type: str) -> bool:
    """Restrict the generic text-model chain to text-only chat protocols."""
    if call_type not in FALLBACK_CALL_TYPES:
        return False
    def contains_media(value: Any) -> bool:
        if isinstance(value, dict):
            if value.get("type") in MEDIA_CONTENT_TYPES or MEDIA_CONTENT_KEYS.intersection(value):
                return True
            return any(contains_media(item) for item in value.values())
        if isinstance(value, list):
            return any(contains_media(item) for item in value)
        return False

    return not contains_media(data.get("messages")) and not contains_media(data.get("input"))


@dataclass(frozen=True)
class RoutingState:
    active_model: str | None
    reasoning_effort: str | None = None
    fast_mode: bool = False


@dataclass(frozen=True)
class ModelChoice:
    model_id: str
    display_name: str
    reasoning_efforts: tuple[str, ...] = ()
    provider: str = "Other"
    source_id: str = ""


class RoutingUpdate(BaseModel):
    model: str
    reasoning_effort: str | None = None
    fast_mode: bool | None = None


def _load_choices(deployments: list[dict]) -> tuple[ModelChoice, ...]:
    choices: list[ModelChoice] = []
    owners: dict[str, tuple] = {}
    for deployment in deployments:
        model_id = deployment["model_name"]
        info = deployment.get("model_info") or {}
        if model_id in VIRTUAL_ALIASES:
            continue
        target = deployment["litellm_params"]["model"]
        adapter, sep, wire_id = target.partition("/")
        if model_id != (wire_id if sep else target) or not _public_id_allowed(model_id):
            raise ValueError(f"Model {model_id!r} must use the exact provider ID from {target!r}")
        owner = (adapter, info.get("source_id"), deployment["litellm_params"].get("api_base"))
        if model_id in owners:
            if owners[model_id] != owner:
                raise ValueError(f"Ambiguous provider for model ID {model_id!r}")
            raise ValueError(f"Duplicate configured model ID {model_id!r}")
        owners[model_id] = owner
        if info.get("selectable", True) is False:
            continue
        efforts = info.get("reasoning_efforts") or []
        if not isinstance(efforts, list) or not all(isinstance(effort, str) for effort in efforts):
            raise ValueError(f"reasoning_efforts for {model_id!r} must be a list of strings")
        choices.append(
            ModelChoice(
                model_id=model_id,
                display_name=model_id,
                reasoning_efforts=tuple(efforts),
                provider=str(info.get("provider") or "Other"),
                source_id=str(info.get("source_id") or ""),
            )
        )
    if not choices:
        raise ValueError("litellm config has no selectable physical models")
    return tuple(choices)


def _public_id_allowed(model_id: str) -> bool:
    return (model_id not in VIRTUAL_ALIASES and model_id not in LEGACY_SELECTIONS and model_id != "luna-max"
            and not model_id.startswith(("catalog-openai/", "catalog-antigravity/")) and "*" not in model_id)


class RoutingControlPlane:
    """Own a validated in-memory snapshot backed by an atomic JSON file."""

    def __init__(self, config_path: Path, state_path: Path) -> None:
        self.config_path = config_path
        self.state_path = state_path
        self._lock = threading.RLock()
        config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        self.deployments = config.get("model_list", [])
        aliases = (config.get("router_settings") or {}).get("model_group_alias") or {}
        if set(aliases) - {"default"}:
            raise ValueError("Public model aliases are unsupported. Use exact provider IDs.")
        self.static_choices = _load_choices(self.deployments)
        from subroute.provider_catalog import read_catalog
        try:
            self.catalog = read_catalog(state_path)
        except (OSError, ValueError):
            from subroute.provider_catalog import empty_catalog
            logger.warning("Unable to read subscription inventory")
            self.catalog = empty_catalog()
        if state_path.is_file():
            raw = json.loads(state_path.read_text(encoding="utf-8"))
            model, provider = self._saved_identity(raw)
            if (provider in SUBSCRIPTIONS and _public_id_allowed(model) and raw["active_model"] not in LEGACY_SELECTIONS
                    and model not in self.catalog[provider]):
                from subroute.provider_catalog import _validated_models
                self.catalog[provider] = _validated_models([*self.catalog[provider], model])
        self._publish_catalog_choices()
        self._state = self._load_or_create_state()

    @staticmethod
    def _saved_identity(raw: dict) -> tuple[str, str | None]:
        old = raw["active_model"]
        if old.startswith("catalog-openai/"):
            return old.removeprefix("catalog-openai/"), "openai"
        if old.startswith("catalog-antigravity/"):
            return bytes.fromhex(old.removeprefix("catalog-antigravity/")).decode("ascii"), "gemini"
        if old in LEGACY_SELECTIONS:
            model = LEGACY_SELECTIONS[old]
            if old.startswith(("gemini-subscription", "antigravity-claude")) and raw.get("reasoning_effort"):
                model = model.rsplit("-", 1)[0] + "-" + raw["reasoning_effort"]
                return model, "gemini"
            return model, None
        return old, raw.get("catalog_provider")

    def _catalog_choices(self, catalog: dict) -> dict[str, ModelChoice]:
        choices = {choice.model_id: choice for choice in self.static_choices}
        for provider, (source, label, _) in SUBSCRIPTIONS.items():
            for model in catalog[provider]:
                if not _public_id_allowed(model) or (model in choices and choices[model].source_id != source):
                    raise ValueError(f"Ambiguous provider for model ID {model!r}")
                choice = choices.get(model) or ModelChoice(model, model, provider=label, source_id=source)
                if provider == "openai" and model in catalog["openai_efforts"]:
                    choice = replace(choice, reasoning_efforts=tuple(catalog["openai_efforts"][model]))
                choices[model] = choice
        return choices

    def _publish_catalog_choices(self) -> None:
        choices = self._catalog_choices(self.catalog)
        self.choices = tuple(choices.values())
        self.allowed_models = frozenset(choices)

    def visible_choices(self) -> tuple[ModelChoice, ...]:
        with self._lock:
            current = {source: set(self.catalog[f"{provider}_current"])
                       for provider, (source, _, _) in SUBSCRIPTIONS.items() if self.catalog[provider]}
            current.update(self.catalog["configured_current"])
            unlisted_modalities = {entry["model_name"] for entry in self.deployments
                                   if (entry.get("model_info") or {}).get("mode") == "audio_speech"}
            return tuple(choice for choice in self.choices
                         if choice.model_id in unlisted_modalities or choice.source_id not in current or choice.model_id in current[choice.source_id]
                         or choice.model_id == self._state.active_model)

    def update_configured_inventory(self, source: str, models: list[str], owners: dict[str, str]) -> None:
        from subroute.provider_catalog import write_catalog
        with self._lock:
            previously_listed = self.catalog["configured_current"].get(source, [])
            ownership = {key: value for key, value in self.catalog["owned_by"].items() if key not in previously_listed}
            ownership.update(owners)
            configured = {**self.catalog["configured_current"], source: models}
            catalog = {**self.catalog, "configured_current": configured, "owned_by": ownership}
            if catalog == self.catalog:
                return
            write_catalog(self.state_path, catalog)
            self.catalog = catalog

    def catalog_deployments(self, catalog: dict | None = None) -> list[dict]:
        inventory = self.catalog if catalog is None else catalog
        names = {entry["model_name"] for entry in self.deployments}
        result = []
        for provider, (source, label, adapter) in SUBSCRIPTIONS.items():
            models = [model for model in inventory[provider] if model not in names]
            if not models:
                continue
            connection = next(entry["litellm_params"] for entry in self.deployments
                              if (entry.get("model_info") or {}).get("source_id") == source)
            for model in models:
                result.append({"model_name": model,
                               "litellm_params": {**connection, "model": f"{adapter}/{model}"},
                               "model_info": {"provider": label, "display_name": model, "source_id": source, "disable_background_health_check": True}})
        return result

    def add_catalog_models(self, provider: str, models: list[str], efforts: dict[str, list[str]] | None = None, *, router=None) -> None:
        from subroute.provider_catalog import SavedEffortUnavailable, _validated_efforts, _validated_models, write_catalog
        if provider not in {"openai", "gemini"}:
            raise ValueError("invalid catalog provider")
        with self._lock:
            catalog = {key: (dict(value) if isinstance(value, dict) else list(value)) for key, value in self.catalog.items()}
            catalog[provider] = _validated_models(sorted(set(catalog[provider]) | set(models)))
            catalog[f"{provider}_current"] = _validated_models(models)
            if provider == "openai" and efforts is not None:
                validated_efforts = _validated_efforts(efforts, catalog["openai_current"])
                state = self._state
                slug = state.active_model
                if (slug in validated_efforts and state.reasoning_effort is not None
                        and state.reasoning_effort not in validated_efforts[slug]):
                    raise SavedEffortUnavailable("saved reasoning effort no longer offered")
                catalog["openai_efforts"].update(validated_efforts)
            choices = self._catalog_choices(catalog)
            added = []
            try:
                if router is not None:
                    from litellm.types.router import Deployment
                    existing = set(router.get_model_names())
                    for entry in self.catalog_deployments(catalog):
                        if entry["model_name"] not in existing:
                            deployed = router.add_deployment(Deployment(**entry))
                            if deployed is None:
                                raise ValueError(f"Could not register {entry['model_name']!r}")
                            added.append(deployed.model_info.id)
                if catalog != self.catalog:
                    write_catalog(self.state_path, catalog)
            except Exception:
                for deployment_id in reversed(added):
                    router.delete_deployment(id=deployment_id)
                raise
            self.catalog = catalog
            self.choices = tuple(choices.values())
            self.allowed_models = frozenset(choices)

    def _load_or_create_state(self) -> RoutingState:
        if not self.state_path.exists():
            fallback_model = (
                DEFAULT_TARGET_MODEL
                if DEFAULT_TARGET_MODEL in self.allowed_models
                else "minimax/minimax-m3.1-flash"
                if "minimax/minimax-m3.1-flash" in self.allowed_models
                else self.choices[0].model_id
            )
            initial_model = os.getenv("ACTIVE_MODEL", fallback_model)
            initial_model, _ = self._saved_identity({"active_model": initial_model})
            state = RoutingState(active_model=initial_model)
            self._validate(state)
            self._write_atomic(state)
            return state
        raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        state = RoutingState(
            active_model=raw["active_model"],
            reasoning_effort=raw.get("reasoning_effort"),
            fast_mode=raw.get("fast_mode", False),
        )
        routed_model, _ = self._saved_identity(raw)
        if routed_model not in self.allowed_models:
            logger.warning("Saved model %r is unavailable. Select an exact provider ID in /control.", routed_model)
            fallback = DEFAULT_TARGET_MODEL if DEFAULT_TARGET_MODEL in self.allowed_models else self.choices[0].model_id
            fallback_choice = next(choice for choice in self.choices if choice.model_id == fallback)
            effort = state.reasoning_effort if state.reasoning_effort in fallback_choice.reasoning_efforts else None
            state = replace(state, active_model=fallback, reasoning_effort=effort, fast_mode=False)
            self._validate(state)
            if raw != self._saved_state(state):
                self._write_atomic(state)
            return state
        active_choice = next(
            (choice for choice in self.choices if choice.model_id == routed_model), None
        )
        unsupported_effort = (
            state.reasoning_effort is not None
            and (active_choice is None or state.reasoning_effort not in active_choice.reasoning_efforts)
        )
        state = replace(
            state,
            active_model=routed_model,
            reasoning_effort=None if unsupported_effort else state.reasoning_effort,
            fast_mode=state.fast_mode and active_choice is not None and active_choice.source_id == "openai-subscription",
        )
        self._validate(state)
        if raw != self._saved_state(state):
            self._write_atomic(state)
        return state

    def _saved_state(self, state: RoutingState) -> dict:
        saved = asdict(state)
        if all(choice.model_id != state.active_model for choice in self.static_choices):
            saved["catalog_provider"] = next(provider for provider in SUBSCRIPTIONS if state.active_model in self.catalog[provider])
        return saved

    def _validate(self, state: RoutingState) -> None:
        if state.active_model not in self.allowed_models:
            raise ValueError(f"active model is not selectable: {state.active_model!r}")
        if not isinstance(state.fast_mode, bool):
            raise ValueError("fast_mode must be a boolean")
        active_choice = next(choice for choice in self.choices if choice.model_id == state.active_model)
        if state.fast_mode and active_choice.source_id != "openai-subscription":
            raise ValueError("Fast mode requires an OpenAI subscription target")
        if state.reasoning_effort is not None and state.reasoning_effort not in active_choice.reasoning_efforts:
            raise ValueError(f"reasoning effort {state.reasoning_effort!r} is not supported by {state.active_model!r}")

    def _write_atomic(self, state: RoutingState) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        handle, temporary_name = tempfile.mkstemp(
            dir=self.state_path.parent,
            prefix=f".{self.state_path.name}.",
            suffix=".tmp",
            text=True,
        )
        try:
            with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(self._saved_state(state), stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary_name, self.state_path)
        finally:
            if os.path.exists(temporary_name):
                os.unlink(temporary_name)

    def snapshot(self) -> RoutingState:
        with self._lock:
            return self._state

    def update(self, model: str, **settings: Any) -> RoutingState:
        with self._lock:
            candidate = replace(
                self._state,
                active_model=model,
                reasoning_effort=settings.get("reasoning_effort", self._state.reasoning_effort if model == self._state.active_model else None),
                fast_mode=settings.get("fast_mode", self._state.fast_mode if model == self._state.active_model else False),
            )
            self._validate(candidate)
            self._write_atomic(candidate)
            self._state = candidate
            return candidate

    def resolve(self, requested_model: str | None) -> tuple[str | None, RoutingState]:
        state = self.snapshot()
        if requested_model == "default" and state.active_model is None:
            raise HTTPException(409, "Saved model is unavailable. Select a provider model in /control.")
        return (state.active_model if requested_model == "default" else requested_model), state


def _default_control_plane() -> RoutingControlPlane:
    config_path = Path(os.getenv("LITELLM_CONFIG_PATH", ROOT / "config/litellm.yaml"))
    state_path = Path(
        os.getenv("ACTIVE_MODEL_STATE_PATH", ROOT / "config/active_model.json")
    )
    return RoutingControlPlane(config_path, state_path)


def _install_responses_fallback_boundary() -> None:
    """Keep native failover, but never replay an exposed Responses stream.

    LiteLLM 1.106.2 protects Chat output, while its Responses fallback helper
    still synthesizes continuation instructions after emitted output. There
    is no native setting for this boundary. Retire this small guard when the
    native Responses helper exposes the same pre-output-only policy.
    """
    from litellm import Router

    if getattr(Router, "_subroute_responses_pre_output_only", False):
        return
    original = Router._aresponses_fallback_attempt

    async def pre_output_only(self, e, *args, **kwargs):
        if not e.is_pre_first_chunk:
            if e.original_exception is not None:
                raise e.original_exception from e
            raise e
        async for event in original(self, e, *args, **kwargs):
            yield event

    Router._aresponses_fallback_attempt = pre_output_only
    Router._subroute_responses_pre_output_only = True


class DynamicRoutingPlugin(CustomLogger):
    def __init__(self, control_plane: RoutingControlPlane) -> None:
        super().__init__()
        from subroute.token_counting import install_tool_schema_counting_fix
        install_tool_schema_counting_fix()
        from subroute.thinking import install_messages_tool_ordering
        install_messages_tool_ordering()
        from subroute.responses_stream import install_responses_stream_repair
        install_responses_stream_repair()
        _install_responses_fallback_boundary()
        self.control_plane = control_plane

    async def async_post_call_streaming_iterator_hook(self, user_api_key_dict, response, request_data):
        from subroute.thinking import repair_thinking_starts
        # LiteLLM's Responses bridge emits text deltas but drops the caption
        # from the final snapshot when the same Chat choice contains images.
        # Preserve already-emitted items only on our hosted-image path.
        context = request_data.get("gateway_image_request") or {}
        repair = context.get("protocol") in {"responses", "aresponses"}
        completed_items = {}
        try:
            async for event in preserve_stream_identity(repair_thinking_starts(response)):
                if repair:
                    kind = field(event, "type")
                    if kind == "response.output_item.done":
                        item = field(event, "item")
                        item = item if isinstance(item, dict) else item.model_dump(exclude_none=True)
                        completed_items[item["id"]] = item
                    elif kind == "response.completed":
                        response_obj = field(event, "response")
                        output = field(response_obj, "output") or []
                        ids = {item.get("id") if isinstance(item, dict) else item.id for item in output}
                        response_obj.output = [item for key, item in completed_items.items() if key not in ids] + list(output)
                kind = field(event, "type")
                terminal = {"response.completed": "completed", "response.incomplete": "incomplete",
                            "response.failed": "failed"}.get(kind)
                if terminal is not None:
                    from subroute.experiment_receipts import persist_terminal, record_response
                    record_response(field(event, "response"))
                    try:
                        await persist_terminal(terminal)
                    except Exception as exc:
                        logger.error("Unable to persist experiment terminal receipt: %s", type(exc).__name__)
                yield event
        except BaseException as exc:
            from subroute.experiment_receipts import persist_terminal
            try:
                await persist_terminal("failed", error=exc)
            except Exception as receipt_error:
                logger.error("Unable to persist experiment failure receipt: %s", type(receipt_error).__name__)
            raise

    async def async_post_call_streaming_deployment_hook(self, request_data, response_chunk, call_type):
        # Native Responses events still carry the wire ID before conversion to Chat.
        if field(response_chunk, "type") in {
            "response.created", "response.completed", "response.incomplete", "response.failed"
        }:
            record_provider_model(field(field(response_chunk, "response"), "model"))
            from subroute.experiment_receipts import record_response
            if field(response_chunk, "type") in {"response.completed", "response.incomplete", "response.failed"}:
                record_response(field(response_chunk, "response"))
        else:
            hidden = getattr(response_chunk, "_hidden_params", {}) or {}
            identity = current_model.get()
            if identity is not None and identity.name is None:
                record_provider_model(hidden.get("provider_response_model"))

    async def async_post_call_success_hook(self, data, user_api_key_dict, response):
        identity = current_model.get()
        if not hasattr(response, "__aiter__"):
            from subroute.experiment_receipts import persist_terminal, record_response
            record_response(response)
            status = field(response, "status") or "completed"
            try:
                await persist_terminal(str(status))
            except Exception as exc:
                logger.error("Unable to persist experiment terminal receipt: %s", type(exc).__name__)
        return restore_provider_model(response, identity.name if identity else None)

    async def async_post_call_failure_hook(self, request_data, original_exception, user_api_key_dict, traceback_str=None):
        from subroute.experiment_receipts import persist_terminal
        await persist_terminal("failed", error=original_exception)

    async def async_filter_listed_models(self, user_api_key_dict, model_names):
        visible = {choice.model_id for choice in self.control_plane.visible_choices()}
        return [name for name in model_names if name in visible]

    async def async_pre_call_hook(
        self,
        user_api_key_dict: Any,
        cache: Any,
        data: dict,
        call_type: str,
    ) -> dict | None:
        if call_type in {"anthropic_messages", "aanthropic_messages"}:
            from litellm.llms.anthropic.pass_through.messages.interceptors.advisor import ANTHROPIC_ADVISOR_TOOL_TYPE

            if any(isinstance(tool, dict) and tool.get("type") == ANTHROPIC_ADVISOR_TOOL_TYPE
                   for tool in data.get("tools") or []):
                raise HTTPException(status_code=400, detail="The Advisor tool has been retired.")
        from subroute.plugins.codex_credentials import select_receipt_tag
        select_receipt_tag(data)
        from subroute.experiment_receipts import begin_receipt
        request = data.get("proxy_server_request") or {}
        headers = request.get("headers") or {}
        call_id = next((v for k, v in headers.items() if k.lower() == "x-subroute-receipt"), None)
        begin_receipt(call_id if isinstance(call_id, str) and re.fullmatch(r"[a-f0-9]{32}", call_id) else None,
                      data.get("model"))
        current_model.set(ProviderModel())
        original_requested_model = data.get("model")
        if (isinstance(original_requested_model, str) and original_requested_model not in VIRTUAL_ALIASES
                and original_requested_model not in self.control_plane.allowed_models):
            raise HTTPException(status_code=404, detail="Unknown provider model ID")
        requested_model = original_requested_model
        # This request snapshot is server-owned, never a client override.
        data.pop("gateway_image_request", None)
        if isinstance(data.get("extra_body"), dict):
            data["extra_body"].pop("gateway_image_request", None)
        if call_type in {"aresponses", "responses"}:
            data.setdefault("litellm_metadata", {})
        _, metadata = get_or_create_metadata_bucket(data)
        # Keep the caller-visible identity in server-owned metadata before
        # any routing branch can rewrite data["model"]. Never trust a client
        # supplied routing.requested_model value.
        metadata[RETURN_RAW_MODEL_NAME_METADATA_KEY] = True
        metadata["routing"] = {"requested_model": original_requested_model}
        if requested_model == "auto" and not _fallback_eligible(data, call_type):
            # The global chain is for text-only chat. Preserve media and
            # specialized endpoint semantics by keeping those requests local
            # to their explicitly selected provider route.
            data["disable_fallbacks"] = True
        resolved_model, state = self.control_plane.resolve(requested_model)
        extra_model = (data.get("extra_body") or {}).get("model") if isinstance(data.get("extra_body"), dict) else None
        if extra_model is not None and extra_model != resolved_model:
            raise HTTPException(400, detail="extra_body.model conflicts with the selected provider model ID")
        from subroute.audio import audio_route
        from subroute.plugins.image_tools import image_request_context

        try:
            if any(choice.model_id == resolved_model and choice.source_id == "gemini-subscription"
                   for choice in self.control_plane.choices):
                audio_route(data, call_type)
            image_context = image_request_context(data, call_type) if resolved_model == DEFAULT_TARGET_MODEL else None
        except ValueError as exc:
            raise HTTPException(400, detail=str(exc)) from exc
        if image_context is not None:
            data["disable_fallbacks"] = True
            _, metadata = get_or_create_metadata_bucket(data)
            state = self.control_plane.snapshot()
            metadata["gateway_reasoning_effort"] = None
            metadata["gateway_target_fast_mode"] = False
            metadata["routing"] = {
                "requested_model": original_requested_model, "resolved_model": DEFAULT_TARGET_MODEL,
                "mode": "image_tool",
            }
            data["model"] = DEFAULT_TARGET_MODEL
            data["gateway_image_request"] = image_context
            return data
        if resolved_model == DEFAULT_TARGET_MODEL and call_type in {"image_generation", "aimage_generation"}:
            data["disable_fallbacks"] = True
            from subroute.handlers.codex_images import IMAGE_MODEL, image_options

            try:
                options = image_options(data)
            except CustomLLMError as exc:
                raise HTTPException(exc.status_code, detail=str(exc)) from exc
            _, metadata = get_or_create_metadata_bucket(data)
            state = self.control_plane.snapshot()
            metadata["gateway_reasoning_effort"] = None
            metadata["gateway_target_fast_mode"] = False
            metadata["routing"] = {
                "requested_model": original_requested_model, "resolved_model": IMAGE_MODEL,
                "mode": "image_generation",
            }
            data["model"] = IMAGE_MODEL
            data["image_generation_options"] = options
            return data
        _, metadata = get_or_create_metadata_bucket(data)

        # Capture the override once. Deployment hooks also run for nested
        # LiteLLM translations, so they must never read mutable policy again.
        routed = requested_model == "default"
        metadata["gateway_reasoning_effort"] = state.reasoning_effort if routed else None
        metadata["gateway_target_fast_mode"] = bool(routed and state.fast_mode)
        if resolved_model == requested_model:
            return data

        metadata["routing"] = {
            "requested_model": original_requested_model,
            "resolved_model": resolved_model,
        }
        data["model"] = resolved_model
        logger.debug(
            "resolved model alias requested=%s resolved=%s",
            requested_model,
            resolved_model,
        )
        return data

    async def async_pre_call_deployment_hook(self, kwargs: dict[str, Any], call_type: Any) -> dict | None:
        from subroute.experiment_receipts import record_route
        record_route(kwargs)
        metadata = kwargs.get(get_metadata_variable_name_from_kwargs(kwargs)) or {}
        effort = metadata.get("gateway_reasoning_effort")
        fast_mode = metadata.get("gateway_target_fast_mode") is True
        is_minimax_flash = kwargs.get("model") == MINIMAX_FLASH_PROVIDER_MODEL
        is_minimax_flash_direct = kwargs.get("model") == MINIMAX_FLASH_DIRECT_PROVIDER_MODEL
        if is_minimax_flash and call_type in {
            "aresponses", "responses", "anthropic_messages", "aanthropic_messages",
            "acompletion", "completion",
        }:
            if any(
                kwargs.get(key) is not None and not isinstance(kwargs.get(key), dict)
                for key in ("reasoning", "output_config")
            ):
                return None
            if effort is None:
                effort = self._minimax_flash_caller_effort(kwargs)
            if effort is not None:
                # OpenRouter's pinned LiteLLM cost metadata rejects
                # reasoning_effort for this model. Its native reasoning field
                # also preserves MiniMax's distinct `max` level.
                updated = kwargs.copy()
                requested_effort = kwargs.get("reasoning_effort")
                requested = kwargs.get("reasoning")
                updated["reasoning"] = {
                    **(requested_effort if isinstance(requested_effort, dict) else {}),
                    **(requested if isinstance(requested, dict) else {}),
                    "effort": effort,
                }
                updated.pop("reasoning_effort", None)
                return updated
        if is_minimax_flash_direct and call_type in {
            "aresponses", "responses", "anthropic_messages", "aanthropic_messages",
            "acompletion", "completion",
        }:
            if any(
                kwargs.get(key) is not None and not isinstance(kwargs.get(key), dict)
                for key in ("reasoning", "output_config")
            ):
                return None
            if effort is None:
                effort = self._minimax_flash_caller_effort(kwargs)
        if effort is None and not fast_mode:
            return None
        updated = kwargs.copy()
        if fast_mode and str(kwargs.get("api_base", "")).rstrip("/") == "https://chatgpt.com/backend-api/codex":
            updated["service_tier"] = "fast"
        if effort is None:
            return updated if updated != kwargs else None
        if call_type in {"aresponses", "responses"}:
            updated["reasoning"] = {**(kwargs.get("reasoning") or {}), "effort": effort}
        elif call_type in {"anthropic_messages", "aanthropic_messages"}:
            # LiteLLM 1.101.0 natively maps adaptive thinking/output_config to
            # Responses or Chat reasoning effort. Keep translation in LiteLLM.
            updated["thinking"] = {"type": "adaptive"}
            updated["output_config"] = {**(kwargs.get("output_config") or {}), "effort": effort}
        elif call_type in {"acompletion", "completion"}:
            requested = kwargs.get("reasoning_effort")
            updated["reasoning_effort"] = {**requested, "effort": effort} if isinstance(requested, dict) else effort
        else:
            return None
        return updated

    @staticmethod
    def _minimax_flash_caller_effort(kwargs: dict[str, Any]) -> str | None:
        reasoning_effort = kwargs.get("reasoning_effort")
        if isinstance(reasoning_effort, str):
            return reasoning_effort
        if isinstance(reasoning_effort, dict) and isinstance(reasoning_effort.get("effort"), str):
            return reasoning_effort["effort"]
        for carrier in (kwargs.get("reasoning"), kwargs.get("output_config")):
            if isinstance(carrier, dict) and isinstance(carrier.get("effort"), str):
                return carrier["effort"]
        return None

def _require_local_control_request(request: Request) -> None:
    client_host = request.client.host if request.client else ""
    try:
        ip = ipaddress.ip_address(client_host)
        allow_private = os.getenv("ALLOW_PRIVATE_CONTROL", "0") in ("1", "true", "True")
        if not (ip.is_loopback or (allow_private and ip.is_private)):
            raise HTTPException(status_code=403, detail="control plane is loopback-only")
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="control plane is loopback-only") from exc

    origin = request.headers.get("origin")
    expected_origin = f"{request.url.scheme}://{request.url.netloc}"
    if origin and origin.rstrip("/") != expected_origin.rstrip("/"):
        raise HTTPException(status_code=403, detail="cross-origin control is forbidden")


control_plane = _default_control_plane()
dynamic_routing_plugin = DynamicRoutingPlugin(control_plane)


async def active_model_state(request: Request) -> dict[str, Any]:
    _require_local_control_request(request)
    return asdict(control_plane.snapshot())


async def routing_options(request: Request) -> dict[str, Any]:
    """Presentation data for local control clients, never the request data path."""
    _require_local_control_request(request)
    return {
        "state": asdict(control_plane.snapshot()),
        "models": [asdict(choice) for choice in control_plane.visible_choices()],
    }


async def refresh_model_catalog(request: Request) -> dict[str, Any]:
    _require_local_control_request(request)
    from subroute.provider_catalog import refresh_catalog
    return await refresh_catalog()


async def update_active_model(request: Request) -> dict[str, Any]:
    _require_local_control_request(request)
    content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if content_type != "application/json":
        raise HTTPException(status_code=415, detail="application/json is required")
    try:
        update = RoutingUpdate.model_validate(await request.json())
        settings = update.model_dump(include={"reasoning_effort", "fast_mode"}, exclude_unset=True)
        return asdict(control_plane.update(update.model, **settings))
    except (json.JSONDecodeError, ValidationError) as exc:
        raise HTTPException(status_code=422, detail="invalid routing update") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _responses_count_messages(value: Any) -> list[dict[str, Any]]:
    """Convert the narrow Responses text/image input shape into LiteLLM's counter shape."""
    if isinstance(value, str):
        return [{"role": "user", "content": value}]
    if not isinstance(value, list) or not value:
        raise HTTPException(status_code=422, detail="input must be a string or non-empty message array")
    messages = []
    for message in value:
        if not isinstance(message, dict) or set(message) != {"role", "content"}:
            raise HTTPException(status_code=422, detail="unsupported Responses input item")
        role, content = message["role"], message["content"]
        if role not in {"system", "developer", "user", "assistant"}:
            raise HTTPException(status_code=422, detail="unsupported Responses input role")
        if isinstance(content, str):
            messages.append({"role": role, "content": content})
            continue
        if not isinstance(content, list):
            raise HTTPException(status_code=422, detail="unsupported Responses content")
        converted = []
        for item in content:
            if not isinstance(item, dict):
                raise HTTPException(status_code=422, detail="unsupported Responses content block")
            kind = item.get("type")
            if kind in {"text", "input_text"} and set(item) == {"type", "text"} and isinstance(item["text"], str):
                converted.append({"type": "text", "text": item["text"]})
            elif kind == "input_image" and set(item) <= {"type", "image_url", "detail"}:
                image_url = item.get("image_url")
                detail = item.get("detail", "auto")
                if (not isinstance(image_url, str) or not image_url.startswith("data:image/")
                        or detail not in {"auto", "low", "high"}):
                    raise HTTPException(status_code=422, detail="unsupported image input")
                converted.append({"type": "image_url", "image_url": {"url": image_url, "detail": detail}})
            else:
                raise HTTPException(status_code=422, detail="unsupported Responses content block")
        messages.append({"role": role, "content": converted})
    return messages


async def responses_input_tokens(request: Request, _auth=Depends(user_api_key_auth)) -> dict[str, Any]:
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise HTTPException(status_code=415, detail="application/json is required")
    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="invalid JSON body") from exc
    if not isinstance(payload, dict) or set(payload) != {"model", "input"}:
        raise HTTPException(status_code=422, detail="model and input are required")
    model = payload["model"]
    if not isinstance(model, str) or model not in control_plane.allowed_models:
        raise HTTPException(status_code=404, detail="Unknown provider model ID")
    messages = _responses_count_messages(payload["input"])
    try:
        import litellm
        count = litellm.token_counter(model=model, messages=messages, use_default_image_token_count=True)
    except Exception as exc:
        logger.info("Responses token estimate unavailable for selected model: %s", type(exc).__name__)
        raise HTTPException(status_code=422, detail="LiteLLM could not estimate this input for the selected model") from exc
    if type(count) is not int or count < 0:
        raise HTTPException(status_code=502, detail="LiteLLM returned an invalid token estimate")
    return {"input_tokens": count, "estimated": True, "source": "litellm.token_counter"}


async def experiment_receipt(request: Request, call_id: str,
                             _auth=Depends(user_api_key_auth)):
    _require_local_control_request(request)
    if not re.fullmatch(r"[a-f0-9]{32}", call_id):
        raise HTTPException(status_code=404, detail="Receipt not found")
    try:
        from subroute.experiment_receipts import read_receipt
        receipt = await read_receipt(call_id)
    except Exception as exc:
        logger.error("Experiment receipt lookup failed: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Receipt storage unavailable") from exc
    if receipt is None:
        raise HTTPException(status_code=404, detail="Receipt not found")
    return receipt


def _register_routes() -> None:
    from litellm.proxy.proxy_server import model_info
    routes = (
        ("/api/active-model", active_model_state, "GET"),
        ("/api/active-model", update_active_model, "POST"),
        ("/api/routing-options", routing_options, "GET"),
        ("/api/model-catalog/refresh", refresh_model_catalog, "POST"),
        ("/v1/responses/input_tokens", responses_input_tokens, "POST"),
        ("/v1/experiment-receipts/{call_id}", experiment_receipt, "GET"),
        # The native single-model route accepts one URL segment. OpenRouter IDs include a slash.
        ("/v1/models/{model_id:path}", model_info, "GET"),
        ("/models/{model_id:path}", model_info, "GET"),
    )
    for path, endpoint, method in routes:
        if not any(getattr(route, "path", None) == path and method in (getattr(route, "methods", None) or ())
                   for route in app.routes):
            app.add_api_route(path, endpoint, methods=[method], include_in_schema=False)
        if path == "/v1/responses/input_tokens":
            # LiteLLM's included API router also claims this path. Place the
            # stricter exact-catalog implementation before included routers.
            route = next((route for route in app.router.routes
                          if getattr(route, "path", None) == path and method in (getattr(route, "methods", None) or ())), None)
            if route is not None:
                app.router.routes.remove(route)
                index = next((i for i, item in enumerate(app.router.routes)
                              if type(item).__name__ == "_IncludedRouter"), len(app.router.routes))
                app.router.routes.insert(index, route)


_register_routes()
install_model_directory_metadata(lambda: control_plane)
register_ui_routes(app)
