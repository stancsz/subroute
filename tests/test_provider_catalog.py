from pathlib import Path
from fastapi.testclient import TestClient
from litellm.proxy.proxy_server import app
import pytest
import subroute.plugins.dynamic_router
import subroute.provider_catalog as catalog
from subroute.plugins.dynamic_router import _load_choices
import yaml


@pytest.fixture(autouse=True)
def configured_inventory(monkeypatch):
    async def configured(source, deployments):
        return sorted({entry["model_name"] for entry in deployments})
    monkeypatch.setattr(catalog, "_configured_models", configured)


def test_requested_models_are_present_as_configured_choices():
    choices = {choice.model_id: choice for choice in _load_choices(yaml.safe_load(Path("config/litellm.yaml").read_text())["model_list"])}
    assert choices["gpt-6.1-terra"].provider == "OpenAI"
    for model in ("gemini-3.8-flash-high", "gemini-4-argon-high", "claude-opus-5-5-medium", "claude-sonnet-5-5-medium"):
        assert choices[model].provider == "Antigravity"


def test_model_state_file_is_ignored_and_catalog_cache_path_is_preserved(tmp_path):
    path = tmp_path / "active.json"
    path.write_text("corrupt legacy active state", encoding="utf-8")
    catalog.catalog_path(path).write_text('{"openai": ["cached-model"], "gemini": [], '
        '"openai_current": ["cached-model"], "gemini_current": [], "openai_efforts": {}, '
        '"configured_current": {}, "owned_by": {}}', encoding="utf-8")
    plane = subroute.plugins.dynamic_router.RoutingControlPlane(Path("config/litellm.yaml"), path)
    assert path.read_text(encoding="utf-8") == "corrupt legacy active state"
    assert "cached-model" in plane.allowed_models
    assert catalog.catalog_path(path).name == "active.catalog.json"


def test_configuration_rejects_aliases_synthetic_ids_and_duplicate_deployments():
    def entry(name, target):
        return {"model_name": name, "litellm_params": {"model": f"openai/{target}"}}
    for bad in ([entry("My-Label", "Provider-ID")], [entry("luna-max", "luna-max")],
                [entry("Provider-ID", "Provider-ID")] * 2):
        with pytest.raises(ValueError):
            _load_choices(bad)
    assert _load_choices([entry("catalog-openai/example", "catalog-openai/example")])[0].model_id == "catalog-openai/example"


def test_catalog_refresh_reports_both_providers_and_isolates_failures(monkeypatch, tmp_path):
    monkeypatch.setattr(catalog, "_snapshot", None)
    plane = subroute.plugins.dynamic_router.RoutingControlPlane(Path("config/litellm.yaml"), tmp_path / "active.json")
    monkeypatch.setattr(subroute.plugins.dynamic_router, "control_plane", plane)
    async def openai():
        return ["gpt-6.1-terra"]
    async def gemini():
        raise RuntimeError("do not expose secrets")
    monkeypatch.setattr(catalog, "_openai_models", openai)
    monkeypatch.setattr(catalog, "_gemini_models", gemini)
    client = TestClient(app, client=("127.0.0.1", 50000))
    response = client.post("/api/model-catalog/refresh")
    assert response.status_code == 200
    assert response.json()["openai"]["models"] == ["gpt-6.1-terra"]
    assert response.json()["gemini"]["state"] == "unavailable"
    assert "gpt-6.1-terra" in plane.allowed_models
    assert "secrets" not in response.text
    assert TestClient(app, client=("203.0.113.1", 50000)).post("/api/model-catalog/refresh").status_code == 403


def test_failed_refresh_keeps_previous_provider_inventory(monkeypatch, tmp_path):
    monkeypatch.setattr(catalog, "_snapshot", None)
    plane = subroute.plugins.dynamic_router.RoutingControlPlane(Path("config/litellm.yaml"), tmp_path / "active.json")
    monkeypatch.setattr(subroute.plugins.dynamic_router, "control_plane", plane)
    async def ready():
        return ["model-a"]
    async def failed():
        raise RuntimeError("unavailable")
    monkeypatch.setattr(catalog, "_openai_models", ready)
    async def gemini_ready(): return ["agy-model-a"]
    monkeypatch.setattr(catalog, "_gemini_models", gemini_ready)
    client = TestClient(app, client=("127.0.0.1", 50000))
    assert client.post("/api/model-catalog/refresh").json()["gemini"]["state"] == "ready"
    monkeypatch.setattr(catalog, "_gemini_models", failed)
    stale = client.post("/api/model-catalog/refresh").json()["gemini"]
    assert stale["state"] == "stale"
    assert stale["models"] == ["agy-model-a"]


def test_failed_catalog_write_does_not_report_uninstalled_models_as_stale(monkeypatch, tmp_path):
    monkeypatch.setattr(catalog, "_snapshot", None)
    plane = subroute.plugins.dynamic_router.RoutingControlPlane(Path("config/litellm.yaml"), tmp_path / "active.json")
    monkeypatch.setattr(subroute.plugins.dynamic_router, "control_plane", plane)
    async def ready(): return ["model-a"]
    monkeypatch.setattr(catalog, "_openai_models", ready)
    async def gemini_ready(): return ["agy-model-a"]
    monkeypatch.setattr(catalog, "_gemini_models", gemini_ready)
    def failed_write(*args): raise OSError("fixture")
    monkeypatch.setattr(catalog, "write_catalog", failed_write)
    client = TestClient(app, client=("127.0.0.1", 50000))
    for _ in range(2):
        result = client.post("/api/model-catalog/refresh").json()
        assert result["openai"]["state"] == "unavailable"
        assert result["openai"]["models"] == []
        assert "model-a" not in plane.allowed_models


def test_successful_refresh_updates_visible_models_without_breaking_existing_clients(monkeypatch, tmp_path):
    plane = subroute.plugins.dynamic_router.RoutingControlPlane(Path("config/litellm.yaml"), tmp_path / "active.json")
    monkeypatch.setattr(subroute.plugins.dynamic_router, "control_plane", plane)
    plane.add_catalog_models("openai", ["old-model"])
    plane.add_catalog_models("openai", ["new-model"])
    client = TestClient(app, client=("127.0.0.1", 50000))
    models = {item["model_id"] for item in client.get("/api/routing-options").json()["models"]}
    assert "new-model" in models
    assert "old-model" not in models
    assert "old-model" in plane.allowed_models
    restarted = subroute.plugins.dynamic_router.RoutingControlPlane(Path("config/litellm.yaml"), tmp_path / "active.json")
    assert restarted.catalog["openai_current"] == ["new-model"]
    assert "old-model" in restarted.allowed_models


def test_refreshed_model_survives_restart_and_unlisted_names_are_rejected(monkeypatch, tmp_path):
    import asyncio
    from fastapi import HTTPException
    from subroute.plugins.dynamic_router import RoutingControlPlane, DynamicRoutingPlugin
    import pytest
    path = tmp_path / "active.json"
    plane = RoutingControlPlane(Path("config/litellm.yaml"), path)
    plane.add_catalog_models("openai", ["new-model"])
    restarted = RoutingControlPlane(Path("config/litellm.yaml"), path)
    assert "new-model" in restarted.allowed_models
    assert "new-model" in {choice.model_id for choice in restarted.visible_choices()}
    with pytest.raises(HTTPException) as error:
        asyncio.run(DynamicRoutingPlugin(restarted).async_pre_call_hook(None, None, {"model": "unlisted"}, "completion"))
    assert error.value.status_code == 404
    catalog.catalog_path(path).write_text("invalid", encoding="utf-8")
    recovered = RoutingControlPlane(Path("config/litellm.yaml"), path)
    assert "new-model" not in recovered.allowed_models


def test_catalog_deployments_use_provider_ids_and_dedupe_static_models(tmp_path):
    plane = subroute.plugins.dynamic_router.RoutingControlPlane(Path("config/litellm.yaml"), tmp_path / "active.json")
    plane.add_catalog_models("openai", ["gpt-6.1-terra", "New-Model", "New-Model"])
    plane.add_catalog_models("gemini", ["New-CLI-Model"])
    deployments = {entry["model_name"]: entry["litellm_params"]["model"] for entry in plane.catalog_deployments()}
    assert deployments == {"New-Model": "codex-subscription/New-Model", "New-CLI-Model": "antigravity/New-CLI-Model"}
    before = plane.catalog.copy()
    with pytest.raises(ValueError, match="Ambiguous"):
        plane.add_catalog_models("gemini", ["New-Model"])
    assert before == plane.catalog
    assert len([choice for choice in plane.choices if choice.model_id == "gpt-6.1-terra"]) == 1


def test_legacy_state_cannot_add_unconfirmed_subscription_model(tmp_path):
    from subroute.plugins.dynamic_router import RoutingControlPlane

    path = tmp_path / "active.json"
    path.write_text('{"active_model": "unconfirmed-codex-id", "catalog_provider": "openai"}', encoding="utf-8")

    plane = RoutingControlPlane(Path("config/litellm.yaml"), path)

    assert "unconfirmed-codex-id" not in plane.catalog["openai"]
    assert "unconfirmed-codex-id" not in plane.allowed_models
    assert "unconfirmed-codex-id" not in {choice.model_id for choice in plane.visible_choices()}
    assert path.read_text(encoding="utf-8").endswith('"openai"}')


def test_subscription_menu_requires_last_confirmed_inventory_and_hides_removed_ids(tmp_path):
    from subroute.plugins.dynamic_router import RoutingControlPlane, SUBSCRIPTIONS

    plane = RoutingControlPlane(Path("config/litellm.yaml"), tmp_path / "active.json")
    visible = {choice.model_id for choice in plane.visible_choices()}
    subscription_sources = {source for source, _, _ in SUBSCRIPTIONS.values()}
    assert not {choice.model_id for choice in plane.choices if choice.source_id in subscription_sources} & visible

    plane.add_catalog_models("openai", ["confirmed-old"])
    plane.add_catalog_models("openai", ["confirmed-current"])
    visible = {choice.model_id for choice in plane.visible_choices()}
    assert "confirmed-current" in visible
    assert "confirmed-old" not in visible


def test_model_lookup_with_provider_namespace_respects_access_and_preserves_owner(monkeypatch, tmp_path):
    from litellm.proxy import proxy_server
    from litellm.proxy._types import UserAPIKeyAuth
    from test_codex_proxy_http import _configured_proxy
    module = subroute.plugins.dynamic_router
    plane = module.RoutingControlPlane(Path("config/litellm.yaml"), tmp_path / "active.json")
    monkeypatch.setattr(module, "control_plane", plane)
    model = "minimax/minimax-m3.1-flash"
    plane.update_configured_inventory("openrouter", [model], {model: "publisher-from-api"})
    entries = [item for item in plane.deployments if item["model_name"] in {model, "MiniMax-M3"}]
    with _configured_proxy(dynamic_routing_plugin=module.DynamicRoutingPlugin(plane), provider_model_list=entries) as (client, *_):
        response = client.get("/v1/models/" + model)
        assert response.status_code == 200, response.text
        assert response.json()["id"] == model
        assert response.json()["owned_by"] == "publisher-from-api"
        assert response.json()["provider"] == "OpenRouter"
        rows = {row["id"]: row for row in client.get("/v1/models").json()["data"]}
        assert rows[model]["owned_by"] == "publisher-from-api"
        assert rows["MiniMax-M3"]["owned_by"] == ""
        monkeypatch.setitem(proxy_server.app.dependency_overrides, proxy_server.user_api_key_auth,
                            lambda: UserAPIKeyAuth(api_key="restricted-test", models=["MiniMax-M3"]))
        assert client.get("/v1/models/" + model).status_code == 404


def test_dynamic_codex_private_responses_keep_selected_model(tmp_path):
    import asyncio
    from subroute.plugins.dynamic_router import RoutingControlPlane, DynamicRoutingPlugin
    plane = RoutingControlPlane(Path("config/litellm.yaml"), tmp_path / "active.json")
    plane.add_catalog_models("openai", ["gpt-6.1-terra"])
    data = {"model": "gpt-6.1-terra", "input": "hello", "tools": [{"type": "custom", "name": "x"}]}
    result = asyncio.run(DynamicRoutingPlugin(plane).async_pre_call_hook(None, None, data, "responses"))
    assert result["model"] == "gpt-6.1-terra"
    assert not result.get("disable_fallbacks")


def test_dynamic_codex_private_responses_reach_correct_upstream(monkeypatch, tmp_path):
    import json
    import httpx
    from test_codex_proxy_http import _configured_proxy
    from subroute.plugins.dynamic_router import RoutingControlPlane, DynamicRoutingPlugin
    plane = RoutingControlPlane(Path("config/litellm.yaml"), tmp_path / "active.json")
    plane.add_catalog_models("openai", ["new-codex-model"])
    captured = []
    async def fake_send(self, request, **kwargs):
        captured.append(json.loads(request.content))
        assert captured[-1].get("stream") is True
        terminal = {"id": "resp-fixture", "object": "response", "created_at": 1,
                    "model": "new-codex-model", "output": [], "status": "completed",
                    "usage": {"input_tokens": 1, "output_tokens": 0, "total_tokens": 1}}
        return httpx.Response(200, request=request, content=("data: " + json.dumps({"type": "response.completed", "response": terminal}) + "\n\n").encode(), headers={"content-type": "text/event-stream"})
    monkeypatch.setattr("subroute.plugins.codex_credentials.read_codex_credentials", lambda: ("fixture-token", "fixture-account"))
    monkeypatch.setattr(httpx.AsyncClient, "send", fake_send)
    models = [{"model_name": "new-codex-model", "litellm_params": {
        "model": "codex-subscription/new-codex-model", "api_base": "https://chatgpt.com/backend-api/codex",
        "api_key": "fixture", "store": False, "allowed_openai_params": ["reasoning_effort"],
    }}]
    items = [{"type": "additional_tools", "role": "developer", "tools": []}, {"role": "user", "content": "hello"}]
    callbacks = [DynamicRoutingPlugin(plane)]
    with _configured_proxy(credential_callback=True, additional_callbacks=callbacks, provider_model_list=models) as (client, *_):
        response = client.post("/v1/responses", json={"model": "new-codex-model", "input": items, "stream": True, "store": False})
        conflict = client.post("/v1/responses", json={"model": "new-codex-model", "input": items, "stream": True, "store": False, "extra_body": {"model": "other-model"}})
    assert response.status_code == 200, response.text
    assert "response.completed" in response.text
    events = [json.loads(line[5:].strip()) for line in response.text.splitlines() if line.startswith("data:") and line[5:].strip() not in {"", "[DONE]"}]
    terminal = next(event for event in events if event.get("type") == "response.completed")
    assert terminal["response"]["model"] == "new-codex-model"
    assert captured[0]["model"] == "new-codex-model"
    assert captured[0]["input"] == items
    assert conflict.status_code == 400, conflict.text
    assert len(captured) == 1


def test_dynamic_codex_custom_tool_reaches_native_responses(monkeypatch, tmp_path):
    import json
    import httpx
    from test_codex_proxy_http import _configured_proxy
    from subroute.plugins.dynamic_router import RoutingControlPlane, DynamicRoutingPlugin
    plane = RoutingControlPlane(Path("config/litellm.yaml"), tmp_path / "active.json")
    plane.add_catalog_models("openai", ["new-codex-model"])
    captured = []
    async def fake_send(self, request, **kwargs):
        captured.append(json.loads(request.content))
        output = [{"type": "custom_tool_call", "id": "ctc_fixture", "call_id": "call_fixture",
                   "name": "fixture_tool", "input": "fixture argument"}] if len(captured) == 1 else []
        terminal = {"id": "resp-fixture", "object": "response", "created_at": 1,
                    "model": "new-codex-model", "output": output, "status": "completed",
                    "usage": {"input_tokens": 1, "output_tokens": 0, "total_tokens": 1}}
        return httpx.Response(200, request=request, content=("data: " + json.dumps({"type": "response.completed", "response": terminal}) + "\n\n").encode(), headers={"content-type": "text/event-stream"})
    monkeypatch.setattr("subroute.plugins.codex_credentials.read_codex_credentials", lambda: ("fixture-token", "fixture-account"))
    monkeypatch.setattr(httpx.AsyncClient, "send", fake_send)
    models = [{"model_name": "new-codex-model", "litellm_params": {
        "model": "codex-subscription/new-codex-model", "api_base": "https://chatgpt.com/backend-api/codex",
        "api_key": "fixture", "store": False, "allowed_openai_params": ["reasoning_effort"],
    }}]
    tools = [{"type": "custom", "name": "fixture_tool", "description": "Fixture"}]
    with _configured_proxy(credential_callback=True, dynamic_routing_plugin=DynamicRoutingPlugin(plane), provider_model_list=models) as (client, *_):
        response = client.post("/v1/responses", json={"model": "new-codex-model", "input": "hello", "tools": tools, "stream": True, "store": False})
        continuation = [{"type": "custom_tool_call", "id": "ctc_fixture", "call_id": "call_fixture",
                         "name": "fixture_tool", "input": "fixture argument"},
                        {"type": "custom_tool_call_output", "call_id": "call_fixture", "output": "fixture result"}]
        followup = client.post("/v1/responses", json={"model": "new-codex-model", "input": continuation, "tools": tools, "stream": True, "store": False})
    assert response.status_code == 200, response.text
    assert "response.completed" in response.text
    assert "call_fixture" in response.text and "fixture argument" in response.text
    assert followup.status_code == 200, followup.text
    assert "response.completed" in followup.text
    assert captured[0]["model"] == "new-codex-model"
    assert captured[0]["tools"] == tools
    assert captured[1]["input"] == continuation


@pytest.mark.parametrize(("event_type", "status"), [("response.incomplete", "incomplete"), ("response.failed", "failed")])
def test_dynamic_codex_non_success_stream_is_not_reported_as_completed(monkeypatch, tmp_path, event_type, status):
    import json
    import httpx
    from test_codex_proxy_http import _configured_proxy
    from subroute.plugins.dynamic_router import RoutingControlPlane, DynamicRoutingPlugin
    plane = RoutingControlPlane(Path("config/litellm.yaml"), tmp_path / "active.json")
    plane.add_catalog_models("openai", ["new-codex-model"])
    async def fake_send(self, request, **kwargs):
        terminal = {"id": "resp-fixture", "object": "response", "created_at": 1,
                    "model": "new-codex-model", "output": [], "status": status,
                    "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}
        if status == "incomplete":
            terminal["incomplete_details"] = {"reason": "max_output_tokens"}
        else:
            terminal["error"] = {"code": "server_error", "message": "fixture failure"}
        event = {"type": event_type, "response": terminal}
        return httpx.Response(200, request=request, content=("data: " + json.dumps(event) + "\n\n").encode(), headers={"content-type": "text/event-stream"})
    monkeypatch.setattr("subroute.plugins.codex_credentials.read_codex_credentials", lambda: ("fixture-token", "fixture-account"))
    monkeypatch.setattr(httpx.AsyncClient, "send", fake_send)
    models = [{"model_name": "new-codex-model", "litellm_params": {
        "model": "codex-subscription/new-codex-model", "api_base": "https://chatgpt.com/backend-api/codex",
        "api_key": "fixture", "store": False, "allowed_openai_params": ["reasoning_effort"],
    }}]
    items = [{"type": "additional_tools", "role": "developer", "tools": []}, {"role": "user", "content": "hello"}]
    with _configured_proxy(credential_callback=True, dynamic_routing_plugin=DynamicRoutingPlugin(plane), provider_model_list=models) as (client, *_):
        response = client.post("/v1/responses", json={"model": "new-codex-model", "input": items, "stream": True, "store": False})
    assert response.status_code == 200, response.text
    assert event_type in response.text
    assert "response.completed" not in response.text


def test_dynamic_antigravity_dispatch_uses_discovered_id(monkeypatch, tmp_path):
    import asyncio
    from subroute.handlers import antigravity
    from subroute.plugins.dynamic_router import RoutingControlPlane
    plane = RoutingControlPlane(Path("config/litellm.yaml"), tmp_path / "active.json")
    plane.add_catalog_models("gemini", ["claude-sonnet-5-5-medium"])
    monkeypatch.setattr(subroute.plugins.dynamic_router, "control_plane", plane)
    monkeypatch.setenv("ANTIGRAVITY_BRIDGE_URL", "http://fixture")
    captured = []
    class Response:
        status_code = 200
        def json(self):
            return {"content": "OK", "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}
    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def post(self, url, **kwargs):
            captured.append(kwargs["json"]["model"])
            return Response()
    monkeypatch.setattr(antigravity.httpx, "AsyncClient", Client)
    name = "claude-sonnet-5-5-medium"
    content, _ = asyncio.run(antigravity.invoke_agy(name, "hello"))
    assert content == "OK"
    assert captured == ["claude-sonnet-5-5-medium"]


def test_dynamic_openai_route_dispatches_through_public_proxy(tmp_path):
    from test_codex_proxy_http import _configured_proxy, _request
    from subroute.plugins.dynamic_router import RoutingControlPlane, DynamicRoutingPlugin
    plane = RoutingControlPlane(Path("config/litellm.yaml"), tmp_path / "active.json")
    plane.add_catalog_models("openai", ["new-codex-model"])
    models = [{"model_name": "new-codex-model", "litellm_params": {
        "model": "codex-subscription/new-codex-model", "api_base": "https://fixture.invalid/backend-api/codex",
        "api_key": "fixture", "store": False, "allowed_openai_params": ["reasoning_effort"],
    }}]
    with _configured_proxy(dynamic_routing_plugin=DynamicRoutingPlugin(plane), provider_model_list=models) as (client, upstream, *_):
        for protocol in ("chat", "responses", "messages"):
            path, body = _request(protocol, True)
            body["model"] = "new-codex-model"
            response = client.post(path, json=body)
            assert response.status_code == 200, response.text
            assert "fixture answer" in response.text
            assert {"chat": "[DONE]", "responses": "response.completed", "messages": "message_stop"}[protocol] in response.text
        assert upstream == ["openai/responses/new-codex-model"] * 3


def test_dynamic_catalog_does_not_invent_a_context_limit(monkeypatch, tmp_path):
    import litellm
    import yaml
    from test_codex_proxy_http import _configured_proxy, _request
    from subroute.plugins.dynamic_router import RoutingControlPlane, DynamicRoutingPlugin
    plane = RoutingControlPlane(Path("config/litellm.yaml"), tmp_path / "active.json")
    plane.add_catalog_models("openai", ["new-codex-model"])
    data = yaml.safe_load(Path("config/litellm.yaml").read_text())
    deployment, = plane.catalog_deployments()
    deployment["litellm_params"]["api_base"] = "https://fixture.invalid/backend-api/codex"
    monkeypatch.setattr(litellm, "token_counter", lambda **kwargs: 256001)
    with _configured_proxy(dynamic_routing_plugin=DynamicRoutingPlugin(plane), provider_model_list=[deployment], enable_pre_call_checks=True) as (client, upstream, *_):
        path, body = _request("chat", False)
        body["model"] = "new-codex-model"
        response = client.post(path, json=body)
        assert response.status_code == 200, response.text
        assert upstream == ["openai/responses/new-codex-model"]


def test_unlisted_catalog_models_are_rejected_at_public_protocols_in_all_modes(tmp_path):
    from test_codex_proxy_http import _configured_proxy, _request
    from subroute.plugins.dynamic_router import RoutingControlPlane, DynamicRoutingPlugin
    plane = RoutingControlPlane(Path("config/litellm.yaml"), tmp_path / "active.json")
    models = [{"model_name": "new-codex-model", "litellm_params": {
        "model": "codex-subscription/new-codex-model", "api_base": "https://fixture.invalid/backend-api/codex",
        "api_key": "fixture", "store": False, "allowed_openai_params": ["reasoning_effort"],
    }}]
    with _configured_proxy(dynamic_routing_plugin=DynamicRoutingPlugin(plane), provider_model_list=models) as (client, upstream, *_):
        for protocol in ("chat", "responses", "messages"):
            path, body = _request(protocol, False)
            body["model"] = "not-authorized"
            response = client.post(path, json=body)
            assert response.status_code == 404, (protocol, response.text)
        assert not upstream


def test_dynamic_antigravity_route_through_public_messages(monkeypatch, tmp_path):
    import json
    from litellm.types.utils import Usage
    from test_codex_proxy_http import _configured_proxy, _request
    from subroute.handlers import antigravity
    from subroute.plugins.dynamic_router import RoutingControlPlane, DynamicRoutingPlugin
    plane = RoutingControlPlane(Path("config/litellm.yaml"), tmp_path / "active.json")
    slug = "claude-sonnet-5-5-medium"
    plane.add_catalog_models("gemini", [slug])
    monkeypatch.setattr(subroute.plugins.dynamic_router, "control_plane", plane)
    captured = []
    async def fake_agy(model, prompt, **kwargs):
        captured.append(model)
        return json.dumps({"kind": "text", "text": "fixture answer"}), Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2)
    monkeypatch.setattr(antigravity, "invoke_agy", fake_agy)
    models = [{"model_name": slug, "litellm_params": {
        "model": "antigravity/" + slug, "allowed_openai_params": ["reasoning_effort"],
    }}]
    providers = [{"provider": "antigravity", "custom_handler": antigravity.antigravity_handler}]
    with _configured_proxy(dynamic_routing_plugin=DynamicRoutingPlugin(plane), provider_model_list=models, additional_custom_providers=providers) as (client, *_):
        path, body = _request("messages", True)
        body["model"] = slug
        response = client.post(path, json=body)
        assert response.status_code == 200, response.text
        assert "fixture answer" in response.text and "message_stop" in response.text
        assert captured == [slug]


def test_catalog_menu_uses_provider_names_and_only_current_inventory(monkeypatch, tmp_path):
    plane = subroute.plugins.dynamic_router.RoutingControlPlane(Path("config/litellm.yaml"), tmp_path / "active.json")
    monkeypatch.setattr(subroute.plugins.dynamic_router, "control_plane", plane)
    plane.add_catalog_models("openai", ["gpt-6.1-terra", "new-model"])
    plane.add_catalog_models("gemini", ["gemini-3.8-flash-high", "claude-opus-5-5-medium"])
    client = TestClient(app, client=("127.0.0.1", 50000))
    def models():
        return {entry["model_id"]: entry["display_name"] for entry in client.get("/api/routing-options").json()["models"]}
    result = models()
    assert set(client.get("/api/routing-options").json()) == {"models"}
    assert result["gpt-6.1-terra"] == "gpt-6.1-terra"
    assert result["new-model"] == "new-model"
    assert result["claude-opus-5-5-medium"] == "claude-opus-5-5-medium"
    assert result["gemini-3.8-flash-high"] == "gemini-3.8-flash-high"
    plane.add_catalog_models("gemini", ["gemini-3.8-flash-high", "gemini-3.8-flash-medium"])
    assert "gemini-3.8-flash-high" in models()
    assert "gemini-3.8-flash-medium" in models()
    assert "claude-opus-5-5-medium" not in models()
    assert all(name == label for name, label in models().items())


def test_static_provider_menu_uses_upstream_model_names(monkeypatch, tmp_path):
    plane = subroute.plugins.dynamic_router.RoutingControlPlane(Path("config/litellm.yaml"), tmp_path / "active.json")
    monkeypatch.setattr(subroute.plugins.dynamic_router, "control_plane", plane)
    client = TestClient(app, client=("127.0.0.1", 50000))
    models = {entry["model_id"]: entry["display_name"] for entry in client.get("/api/routing-options").json()["models"]}
    assert models["MiniMax-M3.1-Flash"] == "MiniMax-M3.1-Flash"
    assert models["mimo-v2.6-pro"] == "mimo-v2.6-pro"
    assert models["qwen2.5-coder:7b"] == "qwen2.5-coder:7b"
    assert "claude-opus-5-5-medium" not in models
    plane.add_catalog_models("gemini", ["claude-opus-5-5-medium"])
    models = {entry["model_id"]: entry["display_name"] for entry in client.get("/api/routing-options").json()["models"]}
    assert models["claude-opus-5-5-medium"] == "claude-opus-5-5-medium"


def test_refreshed_known_codex_model_keeps_supported_reasoning_efforts(tmp_path):
    plane = subroute.plugins.dynamic_router.RoutingControlPlane(Path("config/litellm.yaml"), tmp_path / "active.json")
    plane.add_catalog_models("openai", ["gpt-6.1-terra", "unknown-model"])
    choices = {choice.model_id: choice for choice in plane.choices}
    assert "high" in choices["gpt-6.1-terra"].reasoning_efforts
    assert not choices["unknown-model"].reasoning_efforts


def test_restart_with_failed_refresh_retains_last_confirmed_inventory(monkeypatch, tmp_path):
    import asyncio
    from subroute.plugins.dynamic_router import RoutingControlPlane, DynamicRoutingPlugin
    path = tmp_path / "active.json"
    plane = RoutingControlPlane(Path("config/litellm.yaml"), path)
    plane.add_catalog_models("openai", ["previous-model"], {"previous-model": ["low"]})
    plane.add_catalog_models("openai", ["current-model"], {"current-model": ["high"]})
    restarted = RoutingControlPlane(Path("config/litellm.yaml"), path)
    monkeypatch.setattr(subroute.plugins.dynamic_router, "control_plane", restarted)
    monkeypatch.setattr(catalog, "_snapshot", None)
    async def failed(): raise RuntimeError("offline")
    monkeypatch.setattr(catalog, "_openai_models", failed)
    monkeypatch.setattr(catalog, "_gemini_models", failed)
    result = asyncio.run(catalog.refresh_catalog())
    assert result["openai"]["state"] == "stale"
    assert result["openai"]["models"] == ["current-model"]
    choices = {item["model_id"] for item in TestClient(app, client=("127.0.0.1", 50000)).get("/api/routing-options").json()["models"]}
    assert "current-model" in choices
    assert "previous-model" not in choices
    data = {"model": "current-model", "messages": [{"role": "user", "content": "hi"}]}
    routed = asyncio.run(DynamicRoutingPlugin(restarted).async_pre_call_hook(None, None, data, "acompletion"))
    assert routed["model"] == "current-model"
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as error:
        asyncio.run(DynamicRoutingPlugin(restarted).async_pre_call_hook(
            None, None, {"model": "previous-model", "messages": [{"role": "user", "content": "hi"}]}, "acompletion"))
    assert error.value.status_code == 404


def test_refresh_replaces_current_model_efforts_and_retains_removed_history(tmp_path):
    from subroute.plugins.dynamic_router import RoutingControlPlane
    path = tmp_path / "active.json"
    plane = RoutingControlPlane(Path("config/litellm.yaml"), path)
    plane.add_catalog_models("openai", ["current-model", "old-model"], {"current-model": ["low", "high"], "old-model": ["high"]})
    plane.add_catalog_models("openai", ["current-model"], {"current-model": ["medium"]})
    restarted = RoutingControlPlane(Path("config/litellm.yaml"), path)
    choices = {item.model_id: item for item in restarted.choices}
    assert choices["current-model"].reasoning_efforts == ("medium",)
    assert choices["old-model"].reasoning_efforts == ("high",)


def test_refresh_accepts_changed_efforts_without_saved_settings(monkeypatch, tmp_path):
    import asyncio
    from subroute.plugins.dynamic_router import RoutingControlPlane
    path = tmp_path / "active.json"
    plane = RoutingControlPlane(Path("config/litellm.yaml"), path)
    plane.add_catalog_models("openai", ["gpt-new"], {"gpt-new": ["low", "high"]})
    assert next(c for c in plane.choices if c.model_id == "gpt-new").reasoning_efforts == ("low", "high")
    monkeypatch.setattr(subroute.plugins.dynamic_router, "control_plane", plane)
    monkeypatch.setattr(catalog, "_snapshot", None)
    async def changed(): return catalog.ModelInventory(["gpt-new"], {"gpt-new": ["low"]})
    async def other(): return ["gemini-4-argon-medium"]
    monkeypatch.setattr(catalog, "_openai_models", changed)
    monkeypatch.setattr(catalog, "_gemini_models", other)
    result = asyncio.run(catalog.refresh_catalog())
    assert result["openai"]["state"] == "ready"
    assert result["openai"]["models"] == ["gpt-new"]
    assert next(c for c in plane.choices if c.model_id == "gpt-new").reasoning_efforts == ("low",)
    assert next(c for c in RoutingControlPlane(Path("config/litellm.yaml"), path).choices
                if c.model_id == "gpt-new").reasoning_efforts == ("low",)


def test_static_codex_effort_change_does_not_block_provider_refresh(monkeypatch, tmp_path):
    import asyncio
    from subroute.plugins.dynamic_router import RoutingControlPlane
    path = tmp_path / "active.json"
    plane = RoutingControlPlane(Path("config/litellm.yaml"), path)
    monkeypatch.setattr(subroute.plugins.dynamic_router, "control_plane", plane)
    monkeypatch.setattr(catalog, "_snapshot", None)
    async def initial(): return catalog.ModelInventory(["gpt-6.1-terra"], {"gpt-6.1-terra": ["low", "high"]})
    async def changed(): return catalog.ModelInventory(["gpt-6.1-terra"], {"gpt-6.1-terra": ["low"]})
    async def other(): return ["gemini-4-argon-medium"]
    monkeypatch.setattr(catalog, "_openai_models", initial)
    monkeypatch.setattr(catalog, "_gemini_models", other)
    assert asyncio.run(catalog.refresh_catalog())["openai"]["state"] == "ready"
    monkeypatch.setattr(catalog, "_openai_models", changed)
    item = asyncio.run(catalog.refresh_catalog())["openai"]
    assert item["state"] == "ready"
    assert item["models"] == ["gpt-6.1-terra"]
    choice = next(c for c in plane.choices if c.model_id == "gpt-6.1-terra")
    assert choice.reasoning_efforts == ("low",)
    assert next(c for c in RoutingControlPlane(Path("config/litellm.yaml"), path).choices
                if c.model_id == "gpt-6.1-terra").reasoning_efforts == ("low",)
