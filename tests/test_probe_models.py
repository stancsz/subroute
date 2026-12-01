import json

import asyncio
import base64
import struct
import zlib

from scripts.probe_models import probe, probe_responses_image_input, probe_responses_tool_continuation


class Response:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code
        self.is_error = status_code >= 400
    def json(self):
        return self.payload


class ToolClient:
    def __init__(self):
        self.requests = []
    async def post(self, endpoint, json, headers):
        self.requests.append((endpoint, json, headers))
        if len(self.requests) == 1:
            marker = next(word for word in json["input"].split() if word.startswith("subroute_probe_"))
            return Response({"id": "resp_1", "model": json["model"], "status": "completed", "output": [
                {"type": "function_call", "call_id": "call_1", "name": "probe_marker",
                 "arguments": json_module.dumps({"marker": marker})},
            ]})
        marker = next(word for word in self.requests[0][1]["input"].split() if word.startswith("subroute_probe_"))
        return Response({"id": "resp_2", "model": json["model"], "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": marker}]},
        ]})


json_module = json


def test_text_probe_journals_exact_model_request_and_response_ids():
    class TextClient:
        def __init__(self):
            self.headers = None
        async def post(self, endpoint, json, headers):
            self.headers = headers
            return Response({"id": "chatcmpl_1", "model": json["model"], "choices": [
                {"message": {"content": "OK"}},
            ]})

    client = TextClient()
    journal = []
    result = asyncio.run(probe(client, {
        "provider": "OpenAI", "model_id": "gpt-6-luna", "source_id": "openai-subscription",
    }, None, journal))
    assert result["status"] == "passed" and result["response_model"] == "gpt-6-luna"
    assert client.headers["X-Subroute-Receipt"] == result["call_id"]
    assert [row["event"] for row in journal] == ["dispatch", "finished"]
    assert journal[0]["attempt_id"] == journal[1]["attempt_id"] == result["call_id"]
    assert journal[1]["request_id"] == "chatcmpl_1" and journal[1]["model"] == "gpt-6-luna"


def test_responses_tool_continuation_checks_exact_model_and_returned_marker():
    client = ToolClient()
    journal = []
    result = asyncio.run(probe_responses_tool_continuation(client, "gpt-6.2-astra", journal))
    assert result["status"] == "passed" and result["continuation_verified"] is True
    assert len(client.requests) == 2
    assert all(endpoint == "/v1/responses" for endpoint, _, _ in client.requests)
    assert all(payload["model"] == "gpt-6.2-astra" and payload["store"] is False
               for _, payload, _ in client.requests)
    assert all(headers["X-Subroute-Receipt"] == row["attempt_id"]
               for (_, _, headers), row in zip(client.requests, journal[::2]))
    assert len(journal) == 4 and [row["event"] for row in journal] == ["dispatch", "finished"] * 2
    assert client.requests[1][1]["input"][-1]["type"] == "function_call_output"


def test_responses_image_probe_uses_embedded_fixture_and_exact_model():
    class ImageClient:
        def __init__(self):
            self.payload = None
        async def post(self, endpoint, json, headers):
            self.payload = json
            return Response({"id": "resp_image", "model": json["model"], "status": "completed", "output": [
                {"type": "message", "content": [{"type": "output_text", "text": "OK"}]},
            ]})
    client = ImageClient()
    journal = []
    result = asyncio.run(probe_responses_image_input(client, "gpt-6-luna", journal))
    assert result["status"] == "passed" and result["image_input_accepted"] is True
    image = client.payload["input"][0]["content"][1]
    assert image["image_url"].startswith("data:image/png;base64,")
    png = base64.b64decode(image["image_url"].split(",", 1)[1], validate=True)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    offset = 8
    while offset < len(png):
        size = struct.unpack(">I", png[offset:offset + 4])[0]
        kind = png[offset + 4:offset + 8]
        data = png[offset + 8:offset + 8 + size]
        expected_crc = struct.unpack(">I", png[offset + 8 + size:offset + 12 + size])[0]
        assert zlib.crc32(kind + data) & 0xffffffff == expected_crc
        offset += size + 12
    assert [row["event"] for row in journal] == ["dispatch", "finished"]
    assert client.payload["model"] == "gpt-6-luna"
