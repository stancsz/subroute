"""Public proxy requests select only exact IDs advertised by the model catalog."""

from __future__ import annotations

from unittest.mock import patch

import pytest
import litellm

from subroute.plugins.dynamic_router import DynamicRoutingPlugin, RoutingControlPlane
from test_codex_proxy_http import _configured_proxy, _request


def _listed_model_plane(tmp_path):
    config = tmp_path / "models.yaml"
    state = tmp_path / "routing-state.json"
    config.write_text(
        """model_list:
  - model_name: gpt-6-luna
    model_info: {source_id: openai-subscription}
    litellm_params: {model: codex-subscription/gpt-6-luna}
  - model_name: gpt-6.1-sol
    model_info: {source_id: openai-subscription}
    litellm_params: {model: codex-subscription/gpt-6.1-sol}
""",
        encoding="utf-8",
    )
    plane = RoutingControlPlane(config, state)
    plane.add_catalog_models("openai", ["gpt-6-luna", "gpt-6.1-sol"])
    return plane


@pytest.mark.parametrize("model", ["gpt-6-luna", "gpt-6.1-sol"])
@pytest.mark.parametrize("protocol", ["chat", "responses", "messages"])
def test_public_proxy_dispatches_each_listed_model_by_exact_id(tmp_path, monkeypatch, model, protocol):
    monkeypatch.setattr(litellm, "token_counter", lambda **kwargs: 1)
    plane = _listed_model_plane(tmp_path)
    plugin = DynamicRoutingPlugin(plane)

    with patch("subroute.plugins.dynamic_router.control_plane", plane):
        with _configured_proxy(dynamic_routing_plugin=plugin) as (client, upstream_models, *_):
            path, payload = _request(protocol, stream=False)
            payload["model"] = model
            headers = {"anthropic-version": "2023-06-01"} if protocol == "messages" else {}
            response = client.post(path, json=payload, headers=headers)

    assert response.status_code == 200, response.text
    assert "fixture answer" in response.text
    assert upstream_models == [f"openai/responses/{model}"]


@pytest.mark.parametrize("model", [
    None,
    "",
    " ",
    "unknown-model",
    "default",
    "auto",
    "*",
    "catalog-openai/*",
])
def test_public_proxy_rejects_missing_or_unlisted_model_without_dispatch(tmp_path, monkeypatch, model):
    monkeypatch.setattr(litellm, "token_counter", lambda **kwargs: 1)
    plane = _listed_model_plane(tmp_path)
    plugin = DynamicRoutingPlugin(plane)
    payload = {"messages": [{"role": "user", "content": "must not dispatch"}]}
    if model is not None:
        payload["model"] = model

    with patch("subroute.plugins.dynamic_router.control_plane", plane):
        with _configured_proxy(dynamic_routing_plugin=plugin) as (client, upstream_models, *_):
            response = client.post("/v1/chat/completions", json=payload)

    expected_status = 400 if model is None or (isinstance(model, str) and not model.strip()) else 404
    assert response.status_code == expected_status, response.text
    assert upstream_models == []
