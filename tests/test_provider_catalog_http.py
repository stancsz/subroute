import asyncio
import json

from subroute import provider_catalog


def test_configured_inventory_preserves_tags_and_excludes_unconfigured_local_names(monkeypatch):
    async def get(url, **kwargs):
        assert url == "http://ollama.local/v1/models"
        return {"data": [{"id": "Qwen:7b", "owned_by": "library"}, {"id": "Qwen:7b"},
                         {"id": "my-research-alias:latest", "owned_by": "local"}]}
    monkeypatch.setenv("TEST_OLLAMA_BASE", "http://ollama.local")
    monkeypatch.setattr(provider_catalog, "_get_json", get)
    config = [{"model_name": model, "litellm_params": {"api_base": "os.environ/TEST_OLLAMA_BASE"}}
              for model in ("Qwen:7b", "Qwen:old")]
    models = asyncio.run(provider_catalog._configured_models("ollama", config))
    assert models == ["Qwen:7b"] and models.owners == {"Qwen:7b": "library"}


def test_provider_inventory_filters_hidden_models_and_preserves_public_names(monkeypatch):
    async def fake_get(url, **kwargs):
        assert url.startswith("https://chatgpt.com/backend-api/codex/models?client_version=")
        assert kwargs["timeout"] <= 8
        return {"models": [
            {"slug": "gpt-6.1-terra", "visibility": "list", "supported_in_api": True},
            {"slug": "hidden", "visibility": "hide", "supported_in_api": True},
            {"slug": "not-api", "visibility": "list", "supported_in_api": False},
        ]}
    monkeypatch.setattr(provider_catalog, "read_codex_credentials", lambda: ("token", "account"))
    monkeypatch.setattr(provider_catalog, "_get_json", fake_get)
    assert asyncio.run(provider_catalog._openai_models()) == ["gpt-6.1-terra"]


def test_openai_catalog_uses_current_codex_version_and_lists_visible_astra(monkeypatch):
    async def fake_get(url, **kwargs):
        assert url.endswith("?client_version=0.177.1")
        assert kwargs["headers"]["User-Agent"] == "OpenAI-Codex/0.177.1"
        return {"models": [{
            "slug": "gpt-6.3-astra",
            "visibility": "list",
            "supported_in_api": True,
            "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
        }]}

    monkeypatch.setattr(provider_catalog, "read_codex_credentials", lambda: ("token", "account"))
    monkeypatch.setattr(provider_catalog, "_get_json", fake_get)

    inventory = asyncio.run(provider_catalog._openai_models())

    assert inventory == ["gpt-6.3-astra"]
    assert inventory.efforts == {"gpt-6.3-astra": ["low", "high"]}


def test_openai_refresh_preserves_visible_provider_family_ids(monkeypatch):
    async def fake_get(url, **kwargs):
        return {"models": [
            {"slug": "gpt-6.1-terra", "visibility": "list", "supported_in_api": True},
            {"slug": "gpt-6.2-sol", "visibility": "list", "supported_in_api": True},
            {"slug": "gpt-6.2-astra", "visibility": "list", "supported_in_api": True},
        ]}

    monkeypatch.setattr(provider_catalog, "read_codex_credentials", lambda: ("token", "account"))
    monkeypatch.setattr(provider_catalog, "_get_json", fake_get)

    assert asyncio.run(provider_catalog._openai_models()) == ["gpt-6.1-terra", "gpt-6.2-astra", "gpt-6.2-sol"]


def test_saved_catalog_preserves_provider_family_ids_and_reasoning_levels(tmp_path):
    state_path = tmp_path / "active.json"
    provider_catalog.catalog_path(state_path).write_text(json.dumps({
        "openai": ["gpt-6.1-terra", "gpt-6.2-sol", "gpt-6.2-astra"],
        "gemini": [],
        "openai_current": ["gpt-6.1-terra", "gpt-6.2-sol", "gpt-6.2-astra"],
        "gemini_current": [],
        "openai_efforts": {
            "gpt-6.1-terra": ["high"],
            "gpt-6.2-sol": ["ultra"],
            "gpt-6.2-astra": ["ultra"],
        },
        "configured_current": {},
        "owned_by": {},
    }), encoding="utf-8")

    saved = provider_catalog.read_catalog(state_path)

    assert saved["openai"] == saved["openai_current"] == ["gpt-6.1-terra", "gpt-6.2-astra", "gpt-6.2-sol"]
    assert saved["openai_efforts"] == {
        "gpt-6.1-terra": ["high"], "gpt-6.2-astra": ["ultra"], "gpt-6.2-sol": ["ultra"],
    }


def test_openai_reasoning_efforts_and_catalog_persist_without_model_state(monkeypatch, tmp_path):
    from pathlib import Path
    from subroute.plugins.dynamic_router import RoutingControlPlane
    async def fake_get(url, **kwargs):
        return {"models": [{"slug": "gpt-new", "visibility": "list", "supported_in_api": True,
                            "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}, {"effort": "unknown"}]}]}
    monkeypatch.setattr(provider_catalog, "read_codex_credentials", lambda: ("token", "account"))
    monkeypatch.setattr(provider_catalog, "_get_json", fake_get)
    inventory = asyncio.run(provider_catalog._openai_models())
    state_path = tmp_path / "active.json"
    plane = RoutingControlPlane(Path("config/litellm.yaml"), state_path)
    plane.add_catalog_models("openai", list(inventory), inventory.efforts)
    assert next(c for c in plane.choices if c.model_id == "gpt-new").reasoning_efforts == ("low", "high")
    assert not state_path.exists()
    assert provider_catalog.catalog_path(state_path).exists()
    restored = RoutingControlPlane(Path("config/litellm.yaml"), state_path)
    assert next(c for c in restored.choices if c.model_id == "gpt-new").reasoning_efforts == ("low", "high")
