"""Refresh Subroute and make one inference request per distinct provider model."""

import argparse
import asyncio
import base64
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import time

import httpx


def audio_output(raw: bytes) -> bool:
    return len(raw) > 44 and (raw.startswith((b"RIFF", b"ID3", b"OggS")) or
                              (raw[0] == 0xFF and raw[1] & 0xE0 == 0xE0))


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


async def probe(client, choice, sample):
    model = choice["model_id"]
    row = {"provider": choice["provider"], "requested_model": model, "response_model": None}
    request = probe_request(model, sample)
    if request is None:
        return {**row, "status": "skipped", "reason": "Supply a synthetic speech WAV with --sample-wav."}
    mode, endpoint, payload = request
    row.update(modality=mode, endpoint=endpoint, status="failed")
    start = time.monotonic()
    try:
        response = await client.post(endpoint, json=payload)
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
            row["response_model"] = body.get("model")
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
    print(f"{model}  {row['status']}  {row.get('http_status', '')}  {row['seconds']}s", flush=True)
    return row


async def run(args):
    headers = {}
    if key := os.getenv("GATEWAY_MASTER_KEY"):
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
                return await probe(client, choice, sample)
        rows.extend(await asyncio.gather(*(bounded(choice) for choice in pending)))
    report["results"] = sorted(rows, key=lambda item: (item["provider"], item["requested_model"]))
    report["finished_utc"] = datetime.now(UTC).isoformat()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return int(any(row["status"] != "passed" for row in rows))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:4000")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--sample-wav", type=Path, help="synthetic speech for ASR and the voice-reference probe")
    parser.add_argument("--model", action="append", help="probe only this exact ID; repeat for additional IDs")
    raise SystemExit(asyncio.run(run(parser.parse_args())))
