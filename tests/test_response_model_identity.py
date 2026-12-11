"""The public model field describes the answering provider, including snapshots."""
import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import litellm
import pytest
from litellm.types.utils import ModelResponseStream

from subroute.plugins.dynamic_router import DynamicRoutingPlugin, RoutingControlPlane
from subroute.provider_catalog import empty_catalog, write_catalog
from test_codex_output_contract import responses_server
from test_codex_proxy_http import _configured_proxy, _request


@pytest.mark.parametrize("protocol", ["chat", "responses", "messages"])
@pytest.mark.parametrize("stream", [False, True])
def test_provider_snapshot_survives_every_protocol(tmp_path, protocol, stream):
    snapshot = "gpt-6-luna-Snapshot-27"
    state_path = tmp_path / "active.json"
    catalog = empty_catalog()
    catalog["openai"] = ["gpt-6-luna"]
    catalog["openai_current"] = ["gpt-6-luna"]
    write_catalog(state_path, catalog)
    plane = RoutingControlPlane(Path("config/litellm.yaml"), state_path)
    original = litellm.acompletion
    path, body = _request(protocol, stream)
    body["model"] = "gpt-6-luna"
    with responses_server(reported_model=snapshot) as (base, upstream):
        with _configured_proxy(api_base=base, dynamic_routing_plugin=DynamicRoutingPlugin(plane)) as (client, *_):
            with patch.object(litellm, "acompletion", original):
                response = client.post(path, json=body, headers={"anthropic-version": "2023-06-01"})
    assert response.status_code == 200, response.text
    assert len(upstream) == 1 and upstream[0][1]["model"] == "gpt-6-luna"
    if stream:
        events = [json.loads(line[5:]) for line in response.text.splitlines()
                  if line.startswith("data:") and line[5:].strip() != "[DONE]"]
        names = [part["model"] for event in events for part in
                 (event, event.get("response", {}), event.get("message", {})) if "model" in part]
    else:
        names = [response.json()["model"]]
    assert names and set(names) == {snapshot}, names


def test_native_anthropic_stream_preserves_lifecycle_and_keeps_provider_name():
    from litellm.llms.anthropic.pass_through.adapters.streaming_iterator import (
        AnthropicSSEStream,
        AnthropicStreamWrapper,
    )
    from subroute.plugins.dynamic_router import DynamicRoutingPlugin

    lifecycle = {"advanced": 0, "closed": 0}

    async def source():
        try:
            lifecycle["advanced"] += 1
            yield ModelResponseStream(
                id="fixture", model="provider/model",
                choices=[{"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": None}],
            )
            lifecycle["advanced"] += 1
            yield ModelResponseStream(
                id="fixture", model="provider/model",
                choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}],
            )
        finally:
            lifecycle["closed"] += 1

    async def check():
        stream = AnthropicSSEStream(AnthropicStreamWrapper(source(), model="provider/model"))
        assert isinstance(type(stream).model, property) and type(stream).model.fset is None
        assert lifecycle == {"advanced": 0, "closed": 0}

        plugin = DynamicRoutingPlugin(object())
        frames = [frame async for frame in plugin.async_post_call_streaming_iterator_hook(
            None, stream, {"model": "caller-alias", "metadata": {"routing": {"requested_model": "caller-alias"}}}
        )]
        events = [json.loads(line[6:]) for frame in frames for line in frame.decode().splitlines() if line.startswith("data: ")]
        start = next(event for event in events if event["type"] == "message_start")
        assert start["message"]["model"] == "provider/model"
        assert lifecycle == {"advanced": 2, "closed": 1}

    asyncio.run(check())
