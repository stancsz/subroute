"""Named model reasoning translation, without provider spending."""

import asyncio
import json
from pathlib import Path

import litellm
import pytest
from litellm.types.utils import Usage

from subroute.handlers import antigravity
from subroute.plugins.dynamic_router import DynamicRoutingPlugin, RoutingControlPlane


ROOT = Path(__file__).parents[1]


@pytest.fixture
def control(tmp_path):
    return RoutingControlPlane(ROOT / "config/litellm.yaml", tmp_path / "state.json")


def test_responses_override_preserves_other_reasoning_fields(control):
    plugin = DynamicRoutingPlugin(control)
    data = {"reasoning": {"effort": "medium", "summary": "auto"}, "metadata": {
        "gateway_reasoning_effort": "high",
    }}
    result = asyncio.run(plugin.async_pre_call_deployment_hook(data, "aresponses"))
    assert result["reasoning"] == {"effort": "high", "summary": "auto"}


def test_chat_override_preserves_reasoning_summary_and_original_request(control):
    plugin = DynamicRoutingPlugin(control)
    data = {"reasoning_effort": {"effort": "medium", "summary": "auto"},
            "metadata": {"gateway_reasoning_effort": "low"}}
    result = asyncio.run(plugin.async_pre_call_deployment_hook(data, "acompletion"))
    assert result["reasoning_effort"] == {"effort": "low", "summary": "auto"}
    assert data["reasoning_effort"] == {"effort": "medium", "summary": "auto"}


@pytest.mark.parametrize("provider_metadata", [None, {"label": "client-value"}])
def test_named_model_effort_preserves_provider_metadata(control, provider_metadata):
    plugin = DynamicRoutingPlugin(control)
    data = {"model": "openrouter/minimax/minimax-m3.1-flash", "reasoning_effort": "low",
            "input": [{"role": "user", "content": "hello"}]}
    if provider_metadata is not None:
        data["metadata"] = provider_metadata.copy()
    result = asyncio.run(plugin.async_pre_call_deployment_hook(data, "aresponses"))
    assert result["reasoning"] == {"effort": "low"}
    assert result.get("metadata") == provider_metadata


@pytest.mark.parametrize("protocol", ["chat", "messages"])
@pytest.mark.parametrize("model,effort", [("gpt-6-luna", "high")])
def test_native_codex_bridge_transmits_named_model_effort(control, monkeypatch, protocol, model, effort):
    plugin = DynamicRoutingPlugin(control)
    data = {"model": model, "messages": [{"role": "user", "content": "hello"}]}
    monkeypatch.setattr(litellm, "callbacks", [plugin])
    captured = []

    async def endpoint(**kwargs):
        captured.append(kwargs)
        raise ValueError("captured provider request")

    monkeypatch.setattr(litellm, "aresponses", endpoint)
    with pytest.raises(Exception, match="captured provider request"):
        if protocol == "chat":
            asyncio.run(
                litellm.acompletion(
                    model=f"openai/responses/{model}",
                    messages=data["messages"],
                    metadata={"gateway_reasoning_effort": effort},
                    api_key="fixture",
                    allowed_openai_params=["reasoning_effort"],
                    num_retries=0,
                )
            )
        else:
            asyncio.run(litellm.anthropic.acreate(model=f"openai/responses/{model}", messages=data["messages"], metadata={"gateway_reasoning_effort": effort}, max_tokens=100, api_key="fixture"))
    assert len(captured) == 1
    assert captured[0]["reasoning"]["effort"] == effort


@pytest.mark.parametrize("model", ["gemini-4-argon-high", "claude-opus-5-5-medium", "claude-sonnet-5-5-medium"])
def test_native_antigravity_provider_keeps_named_model(control, monkeypatch, model):
    monkeypatch.setattr(litellm, "drop_params", True)
    plugin = DynamicRoutingPlugin(control)
    monkeypatch.setattr(litellm, "callbacks", [plugin])
    captured = []

    async def fake_agy(model, prompt, **kwargs):
        assert kwargs.get("json_schema") == antigravity.PLAIN_TEXT_SCHEMA
        captured.append((model, None))
        return json.dumps({"kind": "text", "text": "OK"}), Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2)

    monkeypatch.setattr(antigravity, "invoke_agy", fake_agy)
    monkeypatch.setattr(litellm, "custom_provider_map", [
        {"provider": "antigravity", "custom_handler": antigravity.antigravity_handler},
    ])
    result = asyncio.run(litellm.anthropic.acreate(
        model=f"antigravity/{model}", messages=[{"role": "user", "content": "hello"}],
        max_tokens=100, metadata={"gateway_reasoning_effort": "high"}, allowed_openai_params=["reasoning_effort"],
    ))
    assert result["content"][0]["text"] == "OK"
    assert captured == [(model, None)]


@pytest.mark.parametrize(("model", "effort", "unsupported"), [
    ("gemini-4-argon-high", "high", "low"),
    ("claude-opus-5-5-medium", "medium", "high"),
])
def test_antigravity_requires_the_selected_named_effort_variant(model, effort, unsupported):
    assert antigravity.model_with_effort(model, effort) == model
    assert antigravity.model_with_effort(model, None) == model
    with pytest.raises(ValueError, match="Unsupported"):
        antigravity.model_with_effort(model, unsupported)
