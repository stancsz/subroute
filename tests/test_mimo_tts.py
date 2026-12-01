"""MiMo TTS keeps the exact upstream model ID and binary audio payload."""

import asyncio
import base64
import json

import httpx
import pytest
from litellm.llms.custom_llm import CustomLLMError

from subroute.handlers.mimo_tts import (
    TTS_MODELS,
    XiaomiChatCompletionsLLM,
)


AUDIO = {
    "id": "audio-fixture",
    "data": base64.b64encode(b"RIFF\x00\x00\x00\x00WAVEfixture").decode("ascii"),
    "expires_at": 1_800_000_000,
    "transcript": "Research sample",
}
DEFAULT_AUDIO = object()


def upstream_payload(model: str, audio=DEFAULT_AUDIO) -> dict:
    return {
        "id": "chatcmpl-fixture",
        "object": "chat.completion",
        "created": 1_800_000_000,
        "model": model,
        "choices": [{
            "index": 0,
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": None, "audio": AUDIO if audio is DEFAULT_AUDIO else audio},
        }],
        "usage": {"prompt_tokens": 2, "completion_tokens": 8, "total_tokens": 10},
    }


def invoke(model: str, *, optional_params=None):
    return asyncio.run(XiaomiChatCompletionsLLM().acompletion(
        model=f"xiaomi-chat-completions/{model}",
        messages=[{"role": "assistant", "content": "Research sample"}],
        api_base="https://token-plan-sgp.xiaomimimo.com/v1",
        custom_prompt_dict={}, model_response=None, print_verbose=lambda *args: None,
        encoding=None, api_key="fixture-key", logging_obj=None,
        optional_params=optional_params or {"audio": {"format": "wav", "voice": "default"}},
    ))


@pytest.mark.parametrize("model", sorted(TTS_MODELS))
def test_mimo_tts_forwards_exact_model_and_preserves_provider_audio(monkeypatch, model):
    calls = []
    payload = upstream_payload(model)
    client_type = httpx.AsyncClient

    def transport(request):
        calls.append(request)
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_type(
        transport=httpx.MockTransport(transport), **kwargs,
    ))
    response = invoke(model, optional_params={
        "audio": {"format": "wav", "voice": "fixture"},
        "temperature": 0,
        "api_key": "must-not-forward",
        "stream": False,
    })

    assert len(calls) == 1
    assert str(calls[0].url) == "https://token-plan-sgp.xiaomimimo.com/v1/chat/completions"
    assert calls[0].headers["authorization"] == "Bearer fixture-key"
    body = json.loads(calls[0].content)
    assert body == {
        "model": model,
        "messages": [{"role": "assistant", "content": "Research sample"}],
        "audio": {"format": "wav", "voice": "fixture"},
        "temperature": 0,
    }
    assert response.model == model
    assert response.id == payload["id"]
    assert response.usage.total_tokens == 10
    assert response.choices[0].message.audio == AUDIO
    assert response.model_dump(exclude_none=False)["choices"][0]["message"]["audio"] == AUDIO


def test_mimo_tts_preserves_null_audio_metadata_without_fabricating_values(monkeypatch):
    model = "mimo-v2.5-tts"
    provider_audio = {**AUDIO, "expires_at": None, "transcript": None}
    payload = upstream_payload(model, provider_audio)
    client_type = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_type(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload)), **kwargs,
    ))

    response = invoke(model)

    assert response.choices[0].message.audio == provider_audio
    assert response.model_dump(exclude_none=False)["choices"][0]["message"]["audio"] == provider_audio


def test_mimo_tts_rejects_a_provider_model_rewrite(monkeypatch):
    payload = upstream_payload("catalog-openai/mimo-v2.5-tts")
    client_type = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_type(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload)), **kwargs,
    ))

    with pytest.raises(CustomLLMError, match="did not match"):
        invoke("mimo-v2.5-tts")


@pytest.mark.parametrize("audio", [{}, {**AUDIO, "data": "not base64!"}, {**AUDIO, "data": ""}])
def test_mimo_tts_rejects_missing_or_invalid_audio(monkeypatch, audio):
    payload = upstream_payload("mimo-v2.5-tts", audio)
    client_type = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_type(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload)), **kwargs,
    ))

    with pytest.raises(CustomLLMError, match="audio"):
        invoke("mimo-v2.5-tts")


def test_mimo_tts_surfaces_upstream_http_status_without_provider_body(monkeypatch):
    client_type = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_type(
        transport=httpx.MockTransport(lambda request: httpx.Response(400, json={"error": {"message": "private"}})), **kwargs,
    ))

    with pytest.raises(CustomLLMError, match="HTTP 400") as caught:
        invoke("mimo-v2.5-tts")
    assert "private" not in str(caught.value)
