"""Refresh Subroute and make one inference request per distinct provider model."""

import argparse
import asyncio
import base64
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import secrets
import struct
import time
from uuid import uuid4
import zlib

import httpx


def audio_output(raw: bytes) -> bool:
    return len(raw) > 44 and (raw.startswith((b"RIFF", b"ID3", b"OggS")) or
                              (raw[0] == 0xFF and raw[1] & 0xE0 == 0xE0))


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + kind + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff))


def _synthetic_png_data_uri() -> str:
    png = (b"\x89PNG\r\n\x1a\n"
           + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
           + _png_chunk(b"IDAT", zlib.compress(b"\x00\xff\xff\xff"))
           + _png_chunk(b"IEND", b""))
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


def _record_dispatch(journal: list[dict], call_id: str, model: str) -> None:
    journal.append({"event": "dispatch", "attempt_id": call_id, "requested_model": model,
                    "transport": "gateway"})


def _record_finished(journal: list[dict], call_id: str, model: str, *, status: str,
                     response_id: str | None, response_model: str | None) -> None:
    journal.append({"event": "finished", "attempt_id": call_id, "requested_model": model,
                    "transport": "gateway", "status": status, "request_id": response_id,
                    "model": response_model})


def probe_request(model, sample):
    """Use the native modality. The optional WAV contains synthetic speech."""
    if model == "speech-2.6-hd":
        return "speech", "/v1/audio/speech", {"model": model, "input": "Model check.", "voice": "English_Graceful_Lady",
                                              "response_format": "mp3"}
    audio = {"format": "wav"}
    if model == "mimo-v2.5-asr":
        if not sample:
            return None
        messages = [{"role": "user", "content": [{"type": "input_audio", "input_audio": {"data": sample}}]}]
        return "asr", "/v1/chat/completions", {"model": model, "messages": messages, "asr_options": {"language": "en"}}
    if model.startswith("mimo-v2.5-tts"):
        messages = [{"role": "assistant", "content": "Model check."}]
        if model == "mimo-v2.5-tts-voicedesign":
            messages.insert(0, {"role": "user", "content": "Use a clear, calm speaking voice."})
        if model == "mimo-v2.5-tts-voiceclone":
            if not sample:
                return None
            audio["voice"] = sample
        return "tts", "/v1/chat/completions", {"model": model, "messages": messages, "audio": audio}
    return "text", "/v1/chat/completions", {"model": model, "messages": [{"role": "user", "content": "Reply with OK."}]}


async def probe(client, choice, sample, journal: list[dict] | None = None):
    model = choice["model_id"]
    row = {"provider": choice["provider"], "requested_model": model, "response_model": None}
    request = probe_request(model, sample)
    if request is None:
        return {**row, "status": "skipped", "reason": "Supply a synthetic speech WAV with --sample-wav."}
    mode, endpoint, payload = request
    row.update(modality=mode, endpoint=endpoint, status="failed")
    start = time.monotonic()
    journal = journal if journal is not None else []
    call_id = uuid4().hex
    _record_dispatch(journal, call_id, model)
    response_id = response_model = None
    try:
        response = await client.post(endpoint, json=payload, headers={"X-Subroute-Receipt": call_id})
        row["http_status"] = response.status_code
        if response.is_error:
            try:
                error = response.json().get("error", {})
                # Store only the error class and first diagnostic line. Omit raw bodies and request headers.
                row["error"] = error.get("type") if isinstance(error, dict) else "provider_error"
                message = str(error.get("message") or "") if isinstance(error, dict) else ""
                message = re.sub(r"(?i)Bearer\s+\S+|(?:sk-|eyJ)[A-Za-z0-9_.-]{8,}|[A-Za-z0-9_/-]{45,}", "[redacted]", message)
                parts = message.split("No fallback model group")[0].splitlines()
                row["reason"] = parts[0][:220] if parts else response.reason_phrase
            except (IndexError, ValueError, AttributeError):
                row["reason"] = response.reason_phrase
        elif mode == "speech":
            row.update(audio_bytes=len(response.content), status="passed" if audio_output(response.content) else "failed")
        else:
            body = response.json()
            response_id = body.get("id") if isinstance(body.get("id"), str) else None
            row["response_model"] = body.get("model")
            response_model = row["response_model"] if isinstance(row["response_model"], str) else None
            message = body["choices"][0]["message"]
            if mode == "tts":
                raw = base64.b64decode(message["audio"]["data"], validate=True)
                row.update(audio_bytes=len(raw), status="passed" if audio_output(raw) else "failed")
            else:
                answer = (message.get("content") or "").strip()
                row["output_characters"] = len(answer)
                if mode == "text":
                    row["replied_ok"] = answer.strip(" .!").upper() == "OK"
                if answer:
                    row["status"] = "passed"
            if choice["source_id"] == "gemini-subscription":
                row["model_evidence"] = "CLI dispatch ID; the bridge does not supply an independent response model"
            response_model = row["response_model"]
            if (not isinstance(response_model, str) or not response_model
                    or response_model in {"auto", "default", "luna-max"}
                    or response_model.startswith(("catalog-openai/", "catalog-antigravity/"))
                    or (choice["source_id"] == "ollama" and response_model == f"ollama/{model}")):
                row.update(status="failed", reason="Response omitted the model ID or used a gateway-generated name")
    except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError) as exc:
        row["reason"] = type(exc).__name__
    row["seconds"] = round(time.monotonic() - start, 2)
    _record_finished(journal, call_id, model,
                     status="completed" if response_model == model and row["status"] == "passed" else "failed",
                     response_id=response_id, response_model=response_model)
    row["call_id"] = call_id
    print(f"{model}  {row['status']}  {row.get('http_status', '')}  {row['seconds']}s", flush=True)
    return row


def _responses_text(body):
    return "".join(part.get("text", "") for item in body.get("output", [])
                   if isinstance(item, dict) and item.get("type") == "message"
                   for part in item.get("content", [])
                   if isinstance(part, dict) and part.get("type") == "output_text")


async def probe_responses_tool_continuation(client, model, journal: list[dict] | None = None):
    marker = "subroute_probe_" + secrets.token_hex(8)
    payload = {
        "model": model, "stream": False, "store": False, "reasoning": {"effort": "low"},
        "input": f"Call probe_marker with the exact marker {marker} and then return the tool result unchanged.",
        "tools": [{"type": "function", "name": "probe_marker", "description": "Echo the supplied marker.",
                   "parameters": {"type": "object", "properties": {"marker": {"type": "string"}},
                                  "required": ["marker"], "additionalProperties": False}}],
        "tool_choice": "required",
    }
    started = time.monotonic()
    journal = journal if journal is not None else []
    row = {"requested_model": model, "mode": "responses_tool_continuation", "status": "failed"}
    try:
        first_call_id = uuid4().hex
        _record_dispatch(journal, first_call_id, model)
        first_response = await client.post("/v1/responses", json=payload,
                                           headers={"X-Subroute-Receipt": first_call_id})
        row["first_http_status"] = first_response.status_code
        if first_response.is_error:
            _record_finished(journal, first_call_id, model, status="failed", response_id=None, response_model=None)
            row["reason"] = "first_response_rejected"
            return row
        first = first_response.json()
        _record_finished(journal, first_call_id, model, status=first.get("status", "failed"),
                         response_id=first.get("id"), response_model=first.get("model"))
        calls = [item for item in first.get("output", []) if item.get("type") == "function_call"]
        if first.get("model") != model or first.get("status") != "completed" or len(calls) != 1:
            row["reason"] = "expected_one_exact_model_tool_call"
            return row
        call = calls[0]
        try:
            arguments = json.loads(call["arguments"])
        except (KeyError, ValueError, TypeError):
            row["reason"] = "invalid_tool_arguments"
            return row
        if (call.get("name") != "probe_marker" or not isinstance(call.get("call_id"), str)
                or arguments != {"marker": marker}):
            row["reason"] = "tool_request_mismatch"
            return row
        continuation = {
            **payload, "tool_choice": "auto",
            "input": [{"role": "user", "content": payload["input"]},
                      {"type": "function_call", "call_id": call["call_id"],
                                           "name": call["name"], "arguments": call["arguments"]},
                      {"type": "function_call_output", "call_id": call["call_id"], "output": marker}],
        }
        second_call_id = uuid4().hex
        _record_dispatch(journal, second_call_id, model)
        second_response = await client.post("/v1/responses", json=continuation,
                                            headers={"X-Subroute-Receipt": second_call_id})
        row["continuation_http_status"] = second_response.status_code
        if second_response.is_error:
            _record_finished(journal, second_call_id, model, status="failed", response_id=None, response_model=None)
            row["reason"] = "continuation_rejected"
            return row
        second = second_response.json()
        _record_finished(journal, second_call_id, model, status=second.get("status", "failed"),
                         response_id=second.get("id"), response_model=second.get("model"))
        output = _responses_text(second)
        row.update(response_model=second.get("model"), terminal_status=second.get("status"),
                   continuation_verified=(second.get("model") == model and second.get("status") == "completed"
                                          and marker in output),
                   status="passed" if (second.get("model") == model and second.get("status") == "completed"
                                        and marker in output) else "failed")
        if row["status"] != "passed":
            row["reason"] = "continuation_output_or_identity_mismatch"
    except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError) as exc:
        row["reason"] = type(exc).__name__
    finally:
        row["seconds"] = round(time.monotonic() - started, 2)
    return row


async def probe_responses_image_input(client, model, journal: list[dict] | None = None):
    # Synthetic one-pixel PNG with valid chunk CRCs. The data URI prevents remote fetching.
    payload = {"model": model, "stream": False, "store": False, "reasoning": {"effort": "low"},
               "input": [{"role": "user", "content": [
                   {"type": "input_text", "text": "Confirm this image input with OK."},
                   {"type": "input_image", "image_url": _synthetic_png_data_uri(), "detail": "low"},
               ]}]}
    started = time.monotonic()
    journal = journal if journal is not None else []
    call_id = uuid4().hex
    _record_dispatch(journal, call_id, model)
    response_id = response_model = None
    row = {"requested_model": model, "mode": "responses_image_input", "status": "failed"}
    try:
        response = await client.post("/v1/responses", json=payload, headers={"X-Subroute-Receipt": call_id})
        row["http_status"] = response.status_code
        if response.is_error:
            try:
                response_body = response.json()
                error = response_body.get("error", {})
                row["error"] = error.get("type") if isinstance(error, dict) else "provider_error"
            except (ValueError, AttributeError):
                pass
            row["reason"] = "image_input_rejected"
            return row
        body = response.json()
        response_id = body.get("id") if isinstance(body.get("id"), str) else None
        response_model = body.get("model") if isinstance(body.get("model"), str) else None
        output = _responses_text(body)
        row.update(response_model=body.get("model"), terminal_status=body.get("status"),
                   image_input_accepted=(body.get("model") == model and body.get("status") == "completed"
                                         and bool(output.strip())),
                   status="passed" if (body.get("model") == model and body.get("status") == "completed"
                                        and bool(output.strip())) else "failed")
        if row["status"] != "passed":
            row["reason"] = "image_response_or_identity_mismatch"
    except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError) as exc:
        row["reason"] = type(exc).__name__
    finally:
        row["seconds"] = round(time.monotonic() - started, 2)
        _record_finished(journal, call_id, model,
                         status="completed" if row.get("terminal_status") == "completed" else "failed",
                         response_id=response_id, response_model=response_model)
        row["call_id"] = call_id
    return row


async def run(args):
    headers = {}
    if key := (os.getenv("GATEWAY_MASTER_KEY") or os.getenv("EXPERTS_API_KEY")):
        headers["Authorization"] = f"Bearer {key}"
    sample = None
    if args.sample_wav:
        raw = args.sample_wav.read_bytes()
        if raw[:4] != b"RIFF" or raw[8:12] != b"WAVE" or len(raw) > 7_500_000:
            raise ValueError("--sample-wav must be a WAV under 7.5 MB")
        sample = "data:audio/wav;base64," + base64.b64encode(raw).decode("ascii")
    async with httpx.AsyncClient(base_url=args.url.rstrip("/"), headers=headers, timeout=180, trust_env=False) as client:
        inventory = (await client.post("/api/model-catalog/refresh")).raise_for_status().json()
        options = (await client.get("/api/routing-options")).raise_for_status().json()
        listing = (await client.get("/v1/models")).raise_for_status().json()["data"]
        choices = options["models"]
        menu = [choice["model_id"] for choice in choices]
        ids = [item["id"] for item in listing]
        if (len(menu) != len(set(menu)) or len(ids) != len(set(ids)) or set(menu) != set(ids)
                or {"auto", "default"} & set(menu) or any(c["display_name"] != c["model_id"] for c in choices)):
            raise ValueError("Model discovery and selector must expose the same unique provider IDs")
        report = {"started_utc": datetime.now(UTC).isoformat(), "gateway": args.url,
                  "selector_and_api_count": len(ids), "active": options["state"], "catalog": inventory}
        probe_journal: list[dict] = []
        if args.verify_unknown_rejected:
            call_id = uuid4().hex
            negative = await client.post("/v1/chat/completions", json={
                "model": "subroute-probe-unlisted-model",
                "messages": [{"role": "user", "content": "This request must be rejected before provider dispatch."}],
            }, headers={"X-Subroute-Receipt": call_id})
            rejection_receipt = await client.get(f"/v1/experiment-receipts/{call_id}")
            receipt = rejection_receipt.json() if rejection_receipt.status_code == 200 else {}
            receipt_matches_rejection = (rejection_receipt.status_code == 404 or (
                rejection_receipt.status_code == 200 and receipt.get("call_id") == call_id
                and receipt.get("requested_model") == "subroute-probe-unlisted-model"
                and receipt.get("terminal_status") == "failed" and receipt.get("provider") is None
                and receipt.get("deployment") is None and receipt.get("response_id") is None))
            passed = negative.status_code == 404 and receipt_matches_rejection
            report["unknown_model_rejection"] = {
                "status": "passed" if passed else "failed",
                "call_id": call_id,
                "http_status": negative.status_code,
                "receipt_http_status": rejection_receipt.status_code,
                "provider_dispatch_expected": False,
                "receipt_available": rejection_receipt.status_code == 200,
                "receipt_status": receipt.get("terminal_status"),
                "receipt_has_provider_route": bool(receipt.get("provider") or receipt.get("deployment")),
            }
        sources = {"openai-subscription": "openai", "gemini-subscription": "gemini"}
        pending = []
        rows = []
        if missing := set(args.model or []) - set(menu):
            raise ValueError(f"IDs absent from refreshed selector: {sorted(missing)}")
        for choice in choices:
            model = choice["model_id"]
            if args.model and model not in args.model:
                continue
            source = choice["source_id"]
            entry = inventory.get(sources.get(source, source), {})
            # MiniMax's speech ID has a separate endpoint and is absent from the text directory.
            if model != "speech-2.6-hd" and (entry.get("state") != "ready" or model not in entry["models"]):
                rows.append({"provider": choice["provider"], "requested_model": model, "response_model": None,
                             "status": "skipped", "reason": "Not confirmed by a fresh provider inventory"})
                continue
            pending.append(choice)
        limits = {source: asyncio.Semaphore(1 if source == "ollama" else 2) for source in {c["source_id"] for c in pending}}
        async def bounded(choice):
            async with limits[choice["source_id"]]:
                return await probe(client, choice, sample, probe_journal)
        rows.extend(await asyncio.gather(*(bounded(choice) for choice in pending)))
    report["results"] = sorted(rows, key=lambda item: (item["provider"], item["requested_model"]))
    if args.responses_capabilities:
        capability_rows = []
        async with httpx.AsyncClient(base_url=args.url.rstrip("/"), headers=headers, timeout=180,
                                     trust_env=False) as client:
            candidates = [choice["model_id"] for choice in pending
                          if args.model is None or choice["model_id"] in args.model]
            for model in candidates:
                capability_rows.append(await probe_responses_tool_continuation(client, model, probe_journal))
                capability_rows.append(await probe_responses_image_input(client, model, probe_journal))
        report["responses_capabilities"] = sorted(
            capability_rows, key=lambda item: (item["requested_model"], item["mode"]))
    report["finished_utc"] = datetime.now(UTC).isoformat()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    journal_path = args.output.with_name("probe-attempts.jsonl")
    journal_path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in probe_journal),
                            encoding="utf-8")
    report["probe_journal"] = str(journal_path)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    capability_rows = report.get("responses_capabilities", [])
    status_rows = [*rows, *capability_rows]
    if args.verify_unknown_rejected:
        status_rows.append(report["unknown_model_rejection"])
    return int(any(row["status"] != "passed" for row in status_rows))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:4000")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--sample-wav", type=Path, help="synthetic speech for ASR and the voice-reference probe")
    parser.add_argument("--model", action="append", help="probe only this exact ID; repeat for additional IDs")
    parser.add_argument("--responses-capabilities", action="store_true",
                        help="Add bounded Responses tool-continuation and synthetic-image checks per selected model.")
    parser.add_argument("--verify-unknown-rejected", action="store_true",
                        help="Send one unlisted ID and require a 404 before provider dispatch; consumes no model response.")
    raise SystemExit(asyncio.run(run(parser.parse_args())))
