"""Public selection accepts catalog IDs and rejects virtual aliases."""

import asyncio
from pathlib import Path

import pytest
from fastapi import HTTPException

from subroute.plugins.dynamic_router import DynamicRoutingPlugin, RoutingControlPlane


CONFIG = Path(__file__).parents[1] / "config" / "litellm.yaml"


def test_auto_alias_is_rejected_by_public_request_hook(tmp_path):
    control = RoutingControlPlane(CONFIG, tmp_path / "policy.json")
    plugin = DynamicRoutingPlugin(control)
    data = {"model": "auto", "messages": [{"role": "user", "content": "hello"}],
            "reasoning_effort": "low"}

    with pytest.raises(HTTPException) as error:
        asyncio.run(plugin.async_pre_call_hook({}, None, data, "acompletion"))
    assert error.value.status_code == 404


def test_streaming_response_keeps_provider_reported_model_name(tmp_path):
    plugin = DynamicRoutingPlugin(RoutingControlPlane(CONFIG, tmp_path / "policy.json"))
    request_data = {
        "model": "gpt-6-sol",
        "metadata": {"routing": {"requested_model": "gpt-6-sol"}},
    }

    async def source():
        yield {"object": "chat.completion.chunk", "model": "mimo-v2.6-pro", "choices": []}

    async def check():
        response = plugin.async_post_call_streaming_iterator_hook(None, source(), request_data)
        chunks = [chunk async for chunk in response]
        assert chunks[0]["model"] == "mimo-v2.6-pro"

    asyncio.run(check())
