"""Preserve Xiaomi MiMo Chat Completions audio responses as returned upstream."""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from typing import Any

import httpx
from litellm.llms.custom_llm import CustomLLM, CustomLLMError
from litellm.types.utils import Choices, GenericStreamingChunk, Message, ModelResponse


TTS_MODELS = frozenset({
    "mimo-v2.5-tts",
    "mimo-v2.5-tts-voiceclone",
    "mimo-v2.5-tts-voicedesign",
})

# Only forward public Chat Completions request parameters. LiteLLM's routing,
# logging, credentials and transport options must never become provider fields.
REQUEST_FIELDS = frozenset({
    "audio", "frequency_penalty", "logit_bias", "logprobs",
    "max_completion_tokens", "max_tokens", "metadata", "modalities", "n",
    "parallel_tool_calls", "presence_penalty", "reasoning_effort",
    "response_format", "seed", "service_tier", "stop", "temperature",
    "tool_choice", "tools", "top_logprobs", "top_p", "user", "verbosity",
})


class MiMoTTSMessage(Message):
    # MiMo returns null for expires_at and transcript. Keep the JSON object as
    # the provider sent it instead of coercing nulls into LiteLLM's stricter
    # ChatCompletionAudioResponse fields.
    audio: dict[str, Any] | None = None


class MiMoTTSChoice(Choices):
    message: MiMoTTSMessage


class MiMoTTSResponse(ModelResponse):
    choices: list[MiMoTTSChoice]


def _response_model(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _validate_audio_response(data: Any, requested_model: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise CustomLLMError(502, "MiMo TTS returned an invalid JSON response")
    if _response_model(data.get("model")) != requested_model:
        raise CustomLLMError(502, "MiMo TTS response model did not match the upstream model ID")
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise CustomLLMError(502, "MiMo TTS response contained no choices")
    for choice in choices:
        message = choice.get("message") if isinstance(choice, dict) else None
        audio = message.get("audio") if isinstance(message, dict) else None
        encoded = audio.get("data") if isinstance(audio, dict) else None
        if not isinstance(encoded, str) or not encoded:
            raise CustomLLMError(502, "MiMo TTS response did not contain audio data")
        try:
            decoded = base64.b64decode(encoded, validate=True)
        except (ValueError, base64.binascii.Error) as exc:
            raise CustomLLMError(502, "MiMo TTS returned invalid base64 audio data") from exc
        if not decoded:
            raise CustomLLMError(502, "MiMo TTS returned empty audio data")
    return data


def _model_response(data: dict[str, Any]) -> MiMoTTSResponse:
    response_id = data.get("id")
    created = data.get("created")
    if not isinstance(response_id, str) or not response_id or type(created) is not int:
        raise CustomLLMError(502, "MiMo TTS response is missing its provider response ID or creation time")
    if data.get("object") != "chat.completion":
        raise CustomLLMError(502, "MiMo TTS returned an unexpected response object")

    choices = []
    for choice in data["choices"]:
        message = choice.get("message")
        if not isinstance(message, dict) or not isinstance(choice.get("finish_reason"), str):
            raise CustomLLMError(502, "MiMo TTS returned an invalid choice")
        try:
            provider_message = MiMoTTSMessage(**message)
            choices.append(MiMoTTSChoice(
                finish_reason=choice["finish_reason"],
                index=choice.get("index", 0),
                message=provider_message,
            ))
        except Exception as exc:
            raise CustomLLMError(502, "MiMo TTS choice did not match the Chat Completions schema") from exc

    core_fields = {"id", "object", "created", "model", "system_fingerprint", "choices", "usage"}
    try:
        return MiMoTTSResponse(
            id=response_id,
            object=data["object"],
            created=created,
            model=data["model"],
            system_fingerprint=data.get("system_fingerprint"),
            choices=choices,
            usage=data.get("usage"),
            **{key: value for key, value in data.items() if key not in core_fields},
        )
    except Exception as exc:
        # Do not expose response bodies, which contain generated audio.
        raise CustomLLMError(502, "MiMo TTS response did not match the Chat Completions schema") from exc


class XiaomiChatCompletionsLLM(CustomLLM):
    """Narrow TTS adapter; public names and response model IDs stay provider-native."""

    async def acompletion(
        self,
        model: str,
        messages: list,
        api_base: str,
        custom_prompt_dict: dict,
        model_response: ModelResponse,
        print_verbose,
        encoding,
        api_key,
        logging_obj,
        optional_params: dict,
        acompletion=None,
        litellm_params=None,
        logger_fn=None,
        headers=None,
        timeout=None,
        client=None,
    ) -> ModelResponse:
        requested_model = model.split("/", 1)[-1]
        if requested_model not in TTS_MODELS:
            raise CustomLLMError(400, "Xiaomi chat audio adapter received an unsupported model ID")
        if optional_params.get("stream"):
            raise CustomLLMError(400, "MiMo TTS requires a buffered audio response")
        if not isinstance(api_base, str) or not api_base.strip():
            raise CustomLLMError(500, "MiMo TTS provider has no API base configured")

        base = api_base.rstrip("/")
        endpoint = base if base.endswith("/chat/completions") else (
            f"{base}/chat/completions" if base.endswith("/v1")
            else f"{base}/v1/chat/completions"
        )
        body = {
            "model": requested_model,
            "messages": messages,
            **{key: value for key, value in optional_params.items() if key in REQUEST_FIELDS},
        }
        request_headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if isinstance(api_key, str) and api_key:
            request_headers["Authorization"] = f"Bearer {api_key}"

        try:
            async with httpx.AsyncClient(timeout=timeout, trust_env=False) as session:
                response = await session.post(endpoint, json=body, headers=request_headers)
        except httpx.TimeoutException as exc:
            raise CustomLLMError(504, "MiMo TTS upstream request timed out") from exc
        except httpx.RequestError as exc:
            raise CustomLLMError(502, "MiMo TTS upstream request failed") from exc
        if not response.is_success:
            raise CustomLLMError(response.status_code, f"MiMo TTS upstream returned HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise CustomLLMError(502, "MiMo TTS upstream returned invalid JSON") from exc

        payload = _validate_audio_response(payload, requested_model)
        return _model_response(payload)

    def streaming(self, *args, **kwargs) -> AsyncIterator[GenericStreamingChunk]:
        raise CustomLLMError(400, "MiMo TTS requires a buffered audio response")

    async def astreaming(self, *args, **kwargs) -> AsyncIterator[GenericStreamingChunk]:
        raise CustomLLMError(400, "MiMo TTS requires a buffered audio response")


xiaomi_chat_completions_handler = XiaomiChatCompletionsLLM()
