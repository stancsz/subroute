import asyncio
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from litellm.proxy.proxy_server import app

import subroute.plugins.dynamic_router as dynamic_routing
from subroute.plugins.dynamic_router import (
    DynamicRoutingPlugin,
    RoutingControlPlane,
)


def make_control_plane(tmp_path: Path, include_speech_models: bool = False, include_codex: bool = False) -> RoutingControlPlane:
    config = tmp_path / "litellm.yaml"
    config.write_text(
        """model_list:
  - model_name: default
    model_info: {selectable: true}
    litellm_params: {model: openai/virtual}
  - model_name: MiniMax-M3
    model_info: {display_name: MiniMax M3, capabilities: [tools, 204k]}
    litellm_params: {model: minimax/MiniMax-M3}
  - model_name: hidden
    model_info: {selectable: false}
    litellm_params: {model: openai/hidden}
  - model_name: qwen2.5-coder:7b
    litellm_params: {model: ollama/qwen2.5-coder:7b}
  - model_name: gemini-3.8-flash-high
    litellm_params: {model: antigravity/gemini-3.8-flash-high}
""",
        encoding="utf-8",
    )
    if include_codex:
        with config.open("a", encoding="utf-8") as output:
            output.write("  - model_name: gpt-6-luna\n    model_info: {source_id: openai-subscription}\n    litellm_params: {model: codex-subscription/gpt-6-luna}\n")
    if include_speech_models:
        config.write_text(
            config.read_text(encoding="utf-8")
            + "  - model_name: mimo-v2.5-asr\n"
              "    model_info: {capabilities: [speech-recognition]}\n"
              "    litellm_params: {model: openai/mimo-v2.5-asr}\n"
              "  - model_name: mimo-v2.5-tts\n"
              "    model_info: {capabilities: [speech-synthesis]}\n"
              "    litellm_params: {model: openai/mimo-v2.5-tts}\n"
              "  - model_name: speech-2.6-hd\n"
              "    model_info: {capabilities: [speech-synthesis]}\n"
              "    litellm_params: {model: minimax/speech-2.6-hd}\n",
            encoding="utf-8",
        )
    control = RoutingControlPlane(config, tmp_path / "routing-state.json")
    if include_codex:
        control.add_catalog_models("openai", ["gpt-6-luna"])
    return control


def run(plugin: DynamicRoutingPlugin, data: dict):
    return asyncio.run(plugin.async_pre_call_hook({}, None, data, "acompletion"))


@pytest.mark.parametrize("protocol", ["acompletion", "aresponses", "anthropic_messages"])
def test_named_api_routes_keep_coding_prompts_on_the_selected_model(tmp_path, protocol):
    control = make_control_plane(tmp_path)
    content = [{"role": "user", "content": "Create a Docker image for this Python service."}]
    data = {"model": "MiniMax-M3", "input" if protocol == "aresponses" else "messages": content}

    reply = asyncio.run(DynamicRoutingPlugin(control).async_pre_call_hook({}, None, data, protocol))

    assert reply["model"] == "MiniMax-M3"
    assert "gateway_image_request" not in reply


def test_candidates_filter_virtual_and_non_selectable_models(tmp_path: Path):
    control = make_control_plane(tmp_path)

    assert [choice.model_id for choice in control.choices] == [
        "MiniMax-M3",
        "qwen2.5-coder:7b",
        "gemini-3.8-flash-high",
    ]
    assert control.choices[0].display_name == "MiniMax-M3"


def test_public_aliases_are_rejected_and_explicit_models_are_unchanged(tmp_path: Path):
    control = make_control_plane(tmp_path)
    plugin = DynamicRoutingPlugin(control)
    explicit = {"model": "qwen2.5-coder:7b"}
    assert run(plugin, explicit) is explicit
    assert explicit["model"] == "qwen2.5-coder:7b"

    for alias in ("default", "auto"):
        with pytest.raises(HTTPException) as error:
            run(plugin, {"model": alias})
        assert error.value.status_code == 404


def test_subscription_model_is_visible_only_after_provider_inventory_confirmation(tmp_path):
    config_path = Path(__file__).parents[1] / "config/litellm.yaml"
    state_path = tmp_path / "state.json"
    control = RoutingControlPlane(config_path, state_path)
    assert "gpt-6.1-terra" not in {choice.model_id for choice in control.visible_choices()}
    control.add_catalog_models("openai", ["gpt-6.1-terra"])
    assert "gpt-6.1-terra" in {choice.model_id for choice in control.visible_choices()}


def test_catalog_preserves_and_selects_provider_sol_and_astra_ids(tmp_path):
    config_path = Path(__file__).parents[1] / "config/litellm.yaml"
    control = RoutingControlPlane(config_path, tmp_path / "state.json")
    models = ["gpt-5.6-sol", "gpt-6-astra"]
    efforts = {"gpt-5.6-sol": ["high"], "gpt-6-astra": ["ultra"]}

    control.add_catalog_models("openai", models, efforts)

    assert all(model in control.allowed_models for model in models)
    assert all(choice.display_name == choice.model_id for choice in control.visible_choices() if choice.model_id in models)
    assert "gpt-6-astra" in {choice.model_id for choice in control.visible_choices()}


def test_framework_routing_hook_does_not_add_advisor_guidance_or_tool(tmp_path, monkeypatch):
    import litellm
    from litellm.caching.caching import DualCache
    from litellm.proxy.utils import ProxyLogging
    from litellm.proxy._types import UserAPIKeyAuth

    control = make_control_plane(tmp_path)
    proxy = ProxyLogging(user_api_key_cache=DualCache())
    monkeypatch.setattr(litellm, "callbacks", [DynamicRoutingPlugin(control)])
    data = {"model": "MiniMax-M3", "messages": [{"role": "user", "content": "hello"}]}
    result = asyncio.run(proxy.pre_call_hook(
        user_api_key_dict=UserAPIKeyAuth(), data=data, call_type="anthropic_messages",
    ))
    assert result["model"] == "MiniMax-M3"
    assert not result.get("tools")
    assert result["messages"] == [{"role": "user", "content": "hello"}]
    assert "gateway_advisor" not in result.get("metadata", {})
    assert "gateway_advisor_decision" not in result.get("metadata", {})

    from litellm.llms.anthropic.pass_through.messages.interceptors.advisor import ANTHROPIC_ADVISOR_TOOL_TYPE

    with pytest.raises(HTTPException, match="retired") as error:
        asyncio.run(DynamicRoutingPlugin(control).async_pre_call_hook({}, None,
            {"model": "MiniMax-M3", "tools": [{"type": ANTHROPIC_ADVISOR_TOOL_TYPE}]},
            "anthropic_messages"))
    assert error.value.status_code == 400


def test_control_routes_share_one_page_and_show_catalog_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    control = make_control_plane(tmp_path)
    monkeypatch.setattr(dynamic_routing, "control_plane", control)
    client = TestClient(app, client=("127.0.0.1", 50000))

    response = client.get("/control")
    assert response.status_code == 200
    assert "Refresh catalog" in response.text
    assert "/control/app.js" in response.text

    assert client.get("/m").status_code == 404
    assert client.get("/s").status_code == 404

    assert client.get("/api/active-model").status_code == 404
    options = client.get("/api/routing-options")
    assert options.status_code == 200
    assert {item["model_id"] for item in options.json()["models"]} == {"MiniMax-M3", "qwen2.5-coder:7b", "gemini-3.8-flash-high"}
    assert client.post("/api/advisor-model", json={}).status_code == 404


def test_control_api_rejects_cross_origin_catalog_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    control = make_control_plane(tmp_path)
    monkeypatch.setattr(dynamic_routing, "control_plane", control)
    client = TestClient(app, client=("127.0.0.1", 50000))

    assert client.get(
        "/api/routing-options",
        headers={"origin": "https://attacker.example"},
    ).status_code == 403
    assert client.post("/api/active-model", json={"model": "default"}).status_code == 404
