from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import HTTPException
import subroute.plugins.dynamic_router as module
from subroute.experiment_receipts import begin_receipt, current_receipt, persist_terminal, read_receipt, record_response, record_route
from subroute.plugins.dynamic_router import _responses_count_messages


def test_responses_count_translation_keeps_text_and_image_markers():
    messages = _responses_count_messages([{
        "role": "user",
        "content": [
            {"type": "input_text", "text": "inspect this"},
            {"type": "input_image", "image_url": "data:image/png;base64,AA==", "detail": "high"},
        ],
    }])
    assert messages == [{"role": "user", "content": [
        {"type": "text", "text": "inspect this"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA==", "detail": "high"}},
    ]}]


@pytest.mark.parametrize("input_value", [
    [{"role": "user", "content": [{"type": "input_file", "file_id": "file_1"}]}],
    [{"role": "tool", "content": "not supported"}],
    [{"role": "user", "content": [{"type": "input_image", "image_url": {"url": "x"}}]}],
])
def test_responses_count_rejects_unsupported_input(input_value):
    with pytest.raises(HTTPException) as error:
        _responses_count_messages(input_value)
    assert error.value.status_code == 422


def test_token_count_route_is_authenticated_exact_model_and_labels_estimate(monkeypatch, tmp_path):
    from litellm.proxy import proxy_server
    from test_codex_proxy_http import _configured_proxy

    plane = module.RoutingControlPlane(module.Path("config/litellm.yaml"), tmp_path / "active.json")
    plane.add_catalog_models("openai", ["gpt-6.2-astra"])
    monkeypatch.setattr(module, "control_plane", plane)
    visible_models = plane.visible_choices()
    calls = []
    monkeypatch.setattr("litellm.token_counter", lambda **kwargs: calls.append(kwargs) or 27)
    with _configured_proxy() as (client, *_):
        valid = client.post("/v1/responses/input_tokens", json={
            "model": "gpt-6.2-astra", "input": [{"role": "user", "content": "probe"}],
        })
        unknown = client.post("/v1/responses/input_tokens", json={"model": "unknown", "input": "probe"})
        malformed = client.post("/v1/responses/input_tokens", json={"model": "gpt-6.2-astra", "input": "probe", "store": True})
    assert valid.status_code == 200, valid.text
    assert valid.json() == {"input_tokens": 27, "estimated": True, "source": "litellm.token_counter"}
    assert unknown.status_code == 404
    assert malformed.status_code == 422
    assert len(calls) == 1 and calls[0]["model"] == "gpt-6.2-astra"
    assert calls[0]["messages"] == [{"role": "user", "content": "probe"}]
    assert plane.visible_choices() == visible_models


def test_receipt_readback_is_authenticated_and_loopback_scoped(monkeypatch):
    from test_codex_proxy_http import _configured_proxy
    call_id = "d" * 32
    async def read_receipt(receipt_id):
        assert receipt_id == call_id
        return {"call_id": call_id, "terminal_status": "completed"}
    monkeypatch.setattr("subroute.experiment_receipts.read_receipt", read_receipt)
    with _configured_proxy() as (client, *_):
        response = client.get(f"/v1/experiment-receipts/{call_id}")
    assert response.status_code == 200, response.text
    assert response.json()["call_id"] == call_id


def test_receipt_records_exact_route_and_terminal_without_request_content(monkeypatch):
    writes = []
    connection_urls = []

    class FakeCursor:
        async def fetchone(self):
            return ("a" * 32, 0, "gpt-6.2-astra", "codex-subscription", "codex-subscription/gpt-6.2-astra",
                    "resp_123", "gpt-6.2-astra", "completed", 12, {"input_tokens": 4}, None, None, None,
                    __import__("datetime").datetime.now(__import__("datetime").timezone.utc))

    class FakeConnection:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def execute(self, query, params=None):
            writes.append((query, params))
            return FakeCursor()

    class FakeAsyncConnection:
        @staticmethod
        async def connect(*args, **kwargs):
            connection_urls.append(args[0])
            return FakeConnection()

    import psycopg
    monkeypatch.setattr(psycopg, "AsyncConnection", FakeAsyncConnection)
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://fixture.invalid/test?connection_limit=8&pool_timeout=10&schema=litellm"
        "&pgbouncer=true&sslaccept=strict&sslmode=require&application_name=subroute-test",
    )
    context = begin_receipt("a" * 32, "gpt-6.2-astra")
    record_route({"model": "codex-subscription/gpt-6.2-astra", "custom_llm_provider": "codex-subscription"})
    record_response({"id": "resp_123", "model": "gpt-6.2-astra", "status": "completed",
                     "usage": {"input_tokens": 4, "output_tokens": 2}})
    asyncio.run(persist_terminal("completed"))
    receipt = asyncio.run(read_receipt("a" * 32))
    insert = writes[1][1]
    assert context is current_receipt()
    assert insert[0:7] == ("a" * 32, "gpt-6.2-astra", "codex-subscription",
                           "codex-subscription/gpt-6.2-astra", "resp_123", "gpt-6.2-astra", "completed")
    assert insert[8].obj == {"input_tokens": 4, "output_tokens": 2}
    assert insert[9:12] == (0, False, None)
    assert "prompt" not in str(writes)
    assert receipt["terminal_status"] == "completed"
    assert receipt["duplicate_count"] == 0
    assert connection_urls == [
        "postgresql://fixture.invalid/test?sslmode=require&application_name=subroute-test",
        "postgresql://fixture.invalid/test?sslmode=require&application_name=subroute-test",
    ]


def test_failure_receipt_keeps_error_class_without_exception_text(monkeypatch):
    captured = []

    class FakeConnection:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def execute(self, query, params=None):
            captured.append(params)

    class FakeAsyncConnection:
        @staticmethod
        async def connect(*args, **kwargs):
            return FakeConnection()

    import psycopg
    monkeypatch.setattr(psycopg, "AsyncConnection", FakeAsyncConnection)
    monkeypatch.setenv("DATABASE_URL", "postgresql://fixture.invalid/test")
    begin_receipt("b" * 32, "gpt-6.2-astra")
    record_route({"model": "codex-subscription/gpt-6.2-astra", "api_base": "https://chatgpt.com/backend-api/codex"})
    asyncio.run(persist_terminal("failed", error=RuntimeError("secret prompt text")))
    row = captured[1]
    assert row[6] == "failed" and row[11] == "RuntimeError"
    assert "secret prompt text" not in str(captured)


def test_read_receipt_initializes_empty_ledger_and_returns_not_found(monkeypatch):
    queries = []

    class Cursor:
        async def fetchone(self):
            return None

    class Connection:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def execute(self, query, params=None):
            queries.append(query)
            return Cursor()

    class AsyncConnection:
        @staticmethod
        async def connect(*args, **kwargs):
            return Connection()

    import psycopg
    monkeypatch.setattr(psycopg, "AsyncConnection", AsyncConnection)
    monkeypatch.setenv("DATABASE_URL", "postgresql://fixture.invalid/test")
    assert asyncio.run(read_receipt("f" * 32)) is None
    assert "CREATE TABLE IF NOT EXISTS subroute_experiment_receipts" in queries[0]
    assert "SELECT call_id" in queries[1]


def test_stream_receipt_is_written_only_at_responses_terminal(monkeypatch):
    from subroute.plugins.dynamic_router import DynamicRoutingPlugin

    stored = []
    async def save(status, *, error=None):
        stored.append((status, current_receipt().response_id if current_receipt() else None,
                       type(error).__name__ if error else None))

    monkeypatch.setattr("subroute.experiment_receipts.persist_terminal", save)
    begin_receipt("c" * 32, "gpt-6.2-astra")

    class Source:
        def __init__(self):
            self.events = iter([
                {"type": "response.output_text.delta", "delta": "partial"},
                {"type": "response.completed", "response": {
                    "id": "resp-terminal", "model": "gpt-6.2-astra", "status": "completed",
                    "usage": {"input_tokens": 8, "output_tokens": 2},
                }},
            ])
        def __aiter__(self):
            return self
        async def __anext__(self):
            try:
                return next(self.events)
            except StopIteration:
                raise StopAsyncIteration

    async def consume():
        result = []
        async for event in DynamicRoutingPlugin(module.control_plane).async_post_call_streaming_iterator_hook(
                None, Source(), {}):
            result.append(event)
            if len(result) == 1:
                assert stored == []
        return result

    events = asyncio.run(consume())
    assert len(events) == 2
    assert stored == [("completed", "resp-terminal", None)]
