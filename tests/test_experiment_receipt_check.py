import json

from scripts.check_experiment_receipts import check


def test_receipt_check_joins_dispatch_and_completion_exactly(monkeypatch, tmp_path):
    call_id = "a" * 32
    path = tmp_path / "executor-attempts.jsonl"
    rows = [
        {"event": "dispatched", "attempt_id": call_id, "requested_model": "gpt-6-luna",
         "executor_transport": "subroute_responses"},
        {"event": "finished", "attempt_id": call_id, "requested_model": "gpt-6-luna",
         "executor_transport": "subroute_responses", "status": "completed",
         "model": "gpt-6-luna", "request_id": "resp_1"},
    ]
    path.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")

    class Response:
        status_code = 200
        def json(self):
            return {"call_id": call_id, "duplicate_count": 0, "requested_model": "gpt-6-luna",
                    "provider": "codex-subscription", "deployment": "codex-subscription/gpt-6-luna",
                    "response_id": "resp_1", "response_model": "gpt-6-luna", "terminal_status": "completed",
                    "latency_ms": 23, "usage": {"input_tokens": 4}, "retry_count": 0,
                    "fallback_used": False, "error_class": None}

    class Client:
        def __init__(self, **kwargs):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def get(self, url):
            assert url.endswith(f"/experiment-receipts/{call_id}")
            return Response()

    monkeypatch.setattr("scripts.check_experiment_receipts.httpx.Client", Client)
    result = check(tmp_path, "http://127.0.0.1:4005")
    assert result["status"] == "pass"
    assert result["dispatch_count"] == result["joined_count"] == 1


def test_receipt_check_keeps_http_client_for_multiple_dispatches(monkeypatch, tmp_path):
    call_ids = ["c" * 32, "d" * 32]
    models = ["gpt-6-luna", "gpt-6.2-astra"]
    rows = []
    receipts = {}
    for call_id, model in zip(call_ids, models):
        response_id = f"resp_{model}"
        rows.extend([
            {"event": "dispatched", "attempt_id": call_id, "requested_model": model,
             "executor_transport": "subroute_responses"},
            {"event": "finished", "attempt_id": call_id, "requested_model": model,
             "executor_transport": "subroute_responses", "status": "completed",
             "model": model, "request_id": response_id},
        ])
        receipts[call_id] = {
            "call_id": call_id, "duplicate_count": 0, "requested_model": model,
            "provider": "codex-subscription", "deployment": f"codex-subscription/{model}",
            "response_id": response_id, "response_model": model, "terminal_status": "completed",
            "latency_ms": 23, "usage": {"input_tokens": 4}, "retry_count": 0,
            "fallback_used": False, "error_class": None,
        }
    path = tmp_path / "executor-attempts.jsonl"
    path.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")

    class Response:
        status_code = 200

        def __init__(self, receipt):
            self.receipt = receipt

        def json(self):
            return self.receipt

    class Client:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url):
            call_id = url.rsplit("/", 1)[-1]
            return Response(receipts[call_id])

    monkeypatch.setattr("scripts.check_experiment_receipts.httpx.Client", Client)
    result = check(tmp_path, "http://127.0.0.1:4005")
    assert result["status"] == "pass"
    assert result["dispatch_count"] == result["joined_count"] == 2
    assert {call["call_id"] for call in result["calls"]} == set(call_ids)


def test_receipt_check_fails_duplicate_and_identity_mismatch(monkeypatch, tmp_path):
    call_id = "b" * 32
    path = tmp_path / "attempts.jsonl"
    path.write_text("\n".join(json.dumps(row) for row in [
        {"event": "dispatch", "attempt_id": call_id, "requested_model": "gpt-6.2-astra", "transport": "gateway"},
        {"event": "finished", "attempt_id": call_id, "requested_model": "gpt-6.2-astra", "transport": "gateway",
         "status": "ok", "model": "gpt-6.2-astra", "request_id": "resp_x"},
    ]), encoding="utf-8")

    class Response:
        status_code = 200
        def json(self):
            return {"call_id": call_id, "duplicate_count": 1, "requested_model": "gpt-6.2-astra",
                    "provider": "codex-subscription", "deployment": "codex-subscription/gpt-6.2-astra",
                    "response_id": "resp_x", "response_model": "other", "terminal_status": "completed",
                    "latency_ms": 10, "usage": None, "retry_count": 0, "fallback_used": False,
                    "error_class": None}

    class Client:
        def __init__(self, **kwargs):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def get(self, url):
            return Response()

    monkeypatch.setattr("scripts.check_experiment_receipts.httpx.Client", Client)
    result = check(tmp_path, "http://127.0.0.1:4005/v1")
    assert result["status"] == "fail"
    assert {"duplicate_receipt", "response_model_mismatch"} <= set(result["calls"][0]["checks"])
