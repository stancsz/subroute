# Subroute local model routing

Serve coding clients through a local LiteLLM endpoint. Subroute maintains
Codex and Antigravity subscription adapters and the local model catalog page.
LiteLLM owns configured API routes, fallbacks and usage reporting.

Production and staging use separate databases and state on one PostgreSQL
server. Antigravity and staging are opt-in Compose profiles.

- Clients choose an exact provider model ID on each request. `default` and `auto` are rejected. Discovery, `/v1/models`, and the local catalog page expose each ID once; the catalog page supports search and copy, and refreshes provider inventories. Responses carry the upstream-reported ID when available. Reasoning effort and speed remain separate settings.
- Codex Chat Completions, Responses and Messages preserve streaming and tool calls.
- Antigravity retains explicit text and audio routes. Codex retains explicit image generation.
- The gateway image contains runtime dependencies. Optional tools run as HTTP clients.

Earlier implementation and acceptance evidence is in Git history and
[the evaluation receipts](docs/evals/receipts).
