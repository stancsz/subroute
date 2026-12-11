<p align="center"><img src="site/assets/subroute-mark.svg" alt="Subroute local model gateway" width="420"></p>

# Subroute

[简体中文](README.zh-CN.md) · [Market position and maturity](docs/market-position.md) · [Optional client tools](clients/README.md)

An earlier Subroute selector showed `gpt-6-luna (catalog-openai/gpt-6-luna)`; a research record using that gateway-made name could not be matched directly to the provider catalog. Subroute gives developers and researchers one local endpoint that accepts caller-selected exact provider IDs, keeps its model directory deduplicated, and checks what each route returns.

## The problem Subroute solves

A model comparison is only useful when its record identifies the model that ran. Gateway aliases, duplicate listings, and rewritten response names make results hard to compare across clients and rerun later. Configuring subscriptions and API providers separately in every coding client adds another source of drift.

Subroute puts those routes behind one local LiteLLM gateway. It exposes the provider's exact model IDs in `GET /v1/models` and the local catalog page, keeps reasoning effort separate from the model name, and preserves the provider-reported response model ID when one is available. The caller chooses the model ID for each request. Provider discovery and one-request probes help distinguish a listed model from a route that actually answered.

## How it works

```mermaid
flowchart TB
    client["Coding client / research script"] -->|"exact model ID"| gateway["Subroute on localhost"]
    gateway -->|"same provider ID"| provider["Subscription, API, or local model"]
    provider -->|"response ID or error"| gateway
    gateway -->|"request, status, IDs"| record["Probe report"]
```

- **Exact identity:** select the same ID the provider lists. Do not encode reasoning effort or speed in a generated model name.
- **One endpoint:** use Chat Completions, Responses, and Anthropic Messages from compatible clients.
- **A useful directory:** refresh provider inventories, sort and deduplicate IDs, and reject ambiguous ownership. Browse and copy IDs at `/control/`.
- **Evidence for each route:** probe a selected ID and record its status, response ID, and provider error without saving generated answer text.
- **Caller-selected identity:** send an exact ID from `GET /v1/models` on every request. The reserved `default` and `auto` values are rejected so they cannot silently change the selected route.

## Run one Spot Advisor model comparison

A research agent can send the same frozen diagnostic through two exact model IDs at equal effort, then join each call to one gateway-owned route receipt. This avoids hand-matching client logs to gateway logs. Receipts include the requested and returned IDs, provider route, response ID, terminal status, latency, usage when available, and retry/fallback outcome. Prompts and tool payloads are not stored in the receipt table.

**Caller and request:** A Spot Advisor coding agent solves the frozen `pilot-numeric-sort` diagnostic once with `gpt-6-luna` and once with `gpt-6.2-astra`, both at medium effort, through Subroute staging.

**Invocation:** From the Subroute checkout, with staging already listening on port 4005, both exact IDs visible in its model list, and `EXPERTS_API_KEY` set in the environment:

```powershell
$advisor = (Resolve-Path ..\spot-advisor).Path
$run = Join-Path $advisor "eval/runs/subroute-numeric-sort-$(Get-Date -Format yyyyMMdd-HHmmss)"
Push-Location $advisor
try {
    python -B eval/run.py --stage pilot --suite diagnostic --case pilot-numeric-sort --seed 20261120 --output $run --transport subroute --base-url http://127.0.0.1:4005/v1 --models gpt-6-luna,gpt-6.2-astra --effort medium
    if ($LASTEXITCODE -ne 0) { throw "Pilot failed; preserve the run." }
    python -B ..\subroute\scripts\check_experiment_receipts.py --run $run --gateway http://127.0.0.1:4005
    if ($LASTEXITCODE -ne 0) { throw "Receipt join failed; do not rerun model requests." }
} finally { Pop-Location }
```

**Expected result:** The run contains `result.json` for each arm under `pilot-numeric-sort/spot_advisor/` and `pilot-numeric-sort/astra_only/`, plus `receipt-check.json`. Both results should have `accepted: true` and `verdict: passed`. The receipt check should report `status: pass` and `joined_count` equal to `dispatch_count`; each completed call must match the requested model ID and response ID, with no retry or fallback. This is a transport and attribution check, not evidence that either model is better. Hands-on time, review frequency, interventions, and no-handoff completion remain unmeasured until observed.

**Next capability:** Run the optional Responses tool-continuation and synthetic-image checks with `scripts/probe_models.py --responses-capabilities` for freshly refreshed exact IDs. Expand the experiment only after both checks and the independent receipt join pass for every selected model.

## Start a local gateway

Prerequisites: Docker Compose v2 and provider credentials for the routes you intend to use. Codex subscription discovery uses `~/.codex/auth.json`. Other API models use the credentials configured in your Compose environment. Antigravity's subscription bridge is optional. The default listener binds to `127.0.0.1`; keep it on the local host.

From the repository root:

```powershell
docker compose up -d --build gateway

Invoke-RestMethod http://127.0.0.1:4000/health/readiness
```

A ready gateway returns `status: healthy` and `db: connected`.

Refresh model discovery and list the exact IDs available to your account:

```powershell
$catalog = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:4000/api/model-catalog/refresh
$catalog.openai.models

$models = Invoke-RestMethod http://127.0.0.1:4000/v1/models
$models.data | Select-Object -ExpandProperty id
```

Open [http://127.0.0.1:4000/control/](http://127.0.0.1:4000/control/) to search the catalog and copy an exact model ID. Refresh the catalog there after changing provider access. Paste the ID into the model field of your client. For OpenAI-compatible clients, set the base URL to `http://127.0.0.1:4000/v1`. Anthropic Messages clients use `http://127.0.0.1:4000` as their base URL.

## Make a request with a fixed model ID

Choose an ID shown by your freshly refreshed `/v1/models` and include it on every request. For example:

```powershell
$body = @{
  model = "gpt-6-luna"
  messages = @(@{ role = "user"; content = "Reply with OK." })
} | ConvertTo-Json -Depth 5

$response = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:4000/v1/chat/completions -ContentType "application/json" -Body $body
$response.model
```

When the provider returns its model ID, the response field reports that ID. A probe of `gpt-6-luna` on 2026-11-30 returned `gpt-6-luna`. Record the requested ID and any `reasoning_effort` separately. Subroute rejects `default` and `auto`; it does not keep a gateway-wide saved model selection.

## Probe model routes

Run a small request against one model:

```powershell
uv run python scripts/probe_models.py --output docs/reports/model-probes.json --model gpt-6-luna
```

The script refreshes discovery first and checks that the catalog page and `/v1/models` contain the same unique IDs. Repeat `--model` to limit a probe to specific models. For MiMo speech recognition and voice-clone checks, provide a short synthetic WAV with `--sample-wav`. The report records requested and returned IDs, HTTP status, a minimal output check, and provider errors. It does not store generated response text.

Install `uv` to run the probe command. To use the optional Antigravity subscription adapter, start its bridge with `docker compose --profile antigravity up -d antigravity`. For a separate local staging database and route state, see [the shared PostgreSQL procedure](docs/operations/shared-postgres.md).

### Observed snapshot

The local probe on 2026-11-30 found 49 unique model IDs. Forty-six probes passed; three provider or bridge failures are detailed in the [full probe report](docs/reports/model-probes-2026-11-30.json). The six listed Sol/Astra IDs each returned HTTP 200 with the exact requested ID in the response; see the [follow-up probe record](docs/reports/model-probes-2026-11-30-sol-astra.json).

These are route smoke checks, not model-quality, cost, performance, or independent compatibility benchmarks. For example, the report records that `mimo-v2.6-pro-ultraspeed` was rejected as unsupported, `gemini-4-carbon-high` timed out, and the Antigravity bridge declined `gpt-oss-120b-medium` after a multi-turn result. Keep these failures visible when deciding what to include in a study.

## Providers and limits

Subroute maintains Codex and Antigravity subscription adapters. Configure API and local providers through LiteLLM's `model_list` in [config/litellm.yaml](config/litellm.yaml). LiteLLM owns standard provider protocols, retries, fallbacks, and usage reporting. The Antigravity CLI bridge buffers output and does not provide an independent response model ID.

Subroute is a single-operator, self-hosted beta. The project has not established broad compatibility across independent deployments or controlled claims about quality, cost, reliability, security, or privacy. See [market position and maturity](docs/market-position.md) for the current evidence and open validation work.

## Feedback

Report a reproducible issue at [GitHub Issues](https://github.com/stancsz/subroute/issues). Include the Subroute revision, endpoint, exact requested model ID, returned model ID, UTC time, and a sanitized probe row. Remove credentials, private prompts, user data, and audio before sharing logs.
