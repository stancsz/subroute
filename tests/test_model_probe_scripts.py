import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]


def load_script(module_name, relative_path):
    spec = importlib.util.spec_from_file_location(module_name, ROOT / relative_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_probe_models_accepts_models_only_routing_options(tmp_path, monkeypatch):
    probe = load_script("probe_models_for_test", "scripts/probe_models.py")
    model = {"model_id": "gpt-probe", "display_name": "gpt-probe", "provider": "OpenAI",
             "source_id": "openai-subscription"}
    inventory = {"openai": {"state": "ready", "models": ["gpt-probe"]}}

    class Response:
        status_code = 200
        is_error = False

        def __init__(self, body):
            self.body = body

        def raise_for_status(self):
            return self

        def json(self):
            return self.body

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, path, **kwargs):
            if path == "/api/model-catalog/refresh":
                return Response(inventory)
            payload = kwargs["json"]
            return Response({"id": "response-probe", "model": payload["model"],
                             "choices": [{"message": {"content": "OK"}}]})

        async def get(self, path):
            if path == "/api/routing-options":
                return Response({"models": [model]})
            if path == "/v1/models":
                return Response({"data": [{"id": model["model_id"]}]})
            raise AssertionError(f"unexpected probe lookup: {path}")

    monkeypatch.setattr(probe.httpx, "AsyncClient", Client)
    output = tmp_path / "probe.json"
    args = SimpleNamespace(url="http://gateway", sample_wav=None, verify_unknown_rejected=False,
                           model=None, output=output, responses_capabilities=False)

    assert asyncio.run(probe.run(args)) == 0
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["selector_and_api_count"] == 1
    assert report["results"][0]["status"] == "passed"
    assert "active" not in report


def test_music_verifier_needs_only_readiness_endpoint_not_saved_policy(tmp_path, monkeypatch):
    verifier = load_script("music_verifier_for_test", "scripts/verify_music_mcp.py")
    requests = []

    class Response:
        status_code = 200

    class HttpClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url):
            requests.append(url)
            return Response()

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def initialize(self):
            return None

        async def list_tools(self):
            return SimpleNamespace(tools=[])

        async def call_tool(self, *args, **kwargs):
            return SimpleNamespace(isError=False, structuredContent={
                "status": "complete", "usage": {"total_tokens": 1}}, content=[])

    class StdioContext:
        async def __aenter__(self):
            return object(), object()

        async def __aexit__(self, *args):
            return None

    monkeypatch.setattr(verifier.httpx, "AsyncClient", HttpClient)
    monkeypatch.setattr(verifier, "ClientSession", lambda *_: Session())
    monkeypatch.setattr(verifier, "stdio_client", lambda *_: StdioContext())
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps([{"case": "one", "tool": "compare_audio", "arguments": {}}]), encoding="utf-8")
    output = tmp_path / "report.json"
    args = SimpleNamespace(manifest=manifest, gateway_url="http://gateway", root=tmp_path,
                           output=output, refusal_recheck_once=False, concurrency=1)

    assert asyncio.run(verifier.run(args)) == 0
    report = json.loads(output.read_text(encoding="utf-8"))
    assert requests == ["http://gateway/health/readiness"]
    assert "policy_before" not in report and "policy_after" not in report
