"""Small Postgres ledger for opt-in experiment call receipts."""

from __future__ import annotations

import json
import os
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_current: ContextVar["ReceiptContext | None"] = ContextVar("subroute_experiment_receipt", default=None)


@dataclass
class ReceiptContext:
    call_id: str
    requested_model: str
    started: float = field(default_factory=time.monotonic)
    provider: str | None = None
    deployment: str | None = None
    response_id: str | None = None
    response_model: str | None = None
    usage: dict[str, Any] | None = None
    retry_count: int | None = None
    fallback_used: bool | None = None
    terminal_written: bool = False


def begin_receipt(call_id: str | None, requested_model: Any) -> ReceiptContext | None:
    if not call_id or not isinstance(requested_model, str):
        _current.set(None)
        return None
    context = ReceiptContext(call_id=call_id, requested_model=requested_model)
    if requested_model not in {"default", "auto"}:
        # Subroute's exact-ID routes use num_retries=0 and have no exact-model
        # fallback chain. These are policy facts, not client-supplied fields.
        context.retry_count = 0
        context.fallback_used = False
    _current.set(context)
    return context


def current_receipt() -> ReceiptContext | None:
    return _current.get()


def record_route(kwargs: dict[str, Any]) -> None:
    context = current_receipt()
    if context is None:
        return
    context.deployment = kwargs.get("model") if isinstance(kwargs.get("model"), str) else None
    provider = kwargs.get("custom_llm_provider")
    api_base = kwargs.get("api_base")
    if api_base == "https://chatgpt.com/backend-api/codex":
        provider = "codex-subscription"
    context.provider = provider if isinstance(provider, str) else None


def record_response(response: Any) -> None:
    context = current_receipt()
    if context is None:
        return
    if hasattr(response, "model_dump"):
        value = response.model_dump(exclude_none=True)
    elif isinstance(response, dict):
        value = response
    else:
        return
    context.response_id = value.get("id") if isinstance(value.get("id"), str) else None
    context.response_model = value.get("model") if isinstance(value.get("model"), str) else None
    usage = value.get("usage")
    if isinstance(usage, dict):
        context.usage = {key: usage[key] for key in (
            "input_tokens", "prompt_tokens", "output_tokens", "completion_tokens", "total_tokens"
        ) if type(usage.get(key)) is int and usage[key] >= 0}


async def _ensure_receipt_table(connection: Any) -> None:
    await connection.execute("""
        CREATE TABLE IF NOT EXISTS subroute_experiment_receipts (
            call_id text PRIMARY KEY,
            duplicate_count integer NOT NULL DEFAULT 0,
            requested_model text NOT NULL,
            provider text,
            deployment text,
            response_id text,
            response_model text,
            terminal_status text NOT NULL,
            latency_ms bigint NOT NULL,
            usage jsonb,
            retry_count integer,
            fallback_used boolean,
            error_class text,
            created_at timestamptz NOT NULL DEFAULT now()
        )
    """)


def _psycopg_dsn(database_url: str) -> str:
    """Keep libpq options and drop Prisma-only URL parameters."""
    parsed = urlsplit(database_url)
    query = parse_qsl(parsed.query, keep_blank_values=True)
    libpq_options = {
        "sslmode", "sslcert", "sslkey", "sslrootcert", "sslpassword", "application_name",
        "connect_timeout", "client_encoding", "options", "service", "gssencmode", "krbsrvname",
        "target_session_attrs",
    }
    supported = [(key, value) for key, value in query if key.lower() in libpq_options]
    if len(supported) == len(query):
        return database_url
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(supported), parsed.fragment))


async def persist_terminal(status: str, *, error: BaseException | None = None) -> None:
    context = current_receipt()
    if context is None or context.terminal_written:
        return
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL is required for experiment receipts")
    database_url = _psycopg_dsn(database_url)
    import psycopg
    from psycopg.types.json import Jsonb

    elapsed_ms = max(0, round((time.monotonic() - context.started) * 1000))
    error_class = type(error).__name__ if error is not None else None
    async with await psycopg.AsyncConnection.connect(database_url, connect_timeout=5) as connection:
        await _ensure_receipt_table(connection)
        await connection.execute("""
            INSERT INTO subroute_experiment_receipts
                (call_id, requested_model, provider, deployment, response_id, response_model,
                 terminal_status, latency_ms, usage, retry_count, fallback_used, error_class)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (call_id) DO UPDATE
                SET duplicate_count = subroute_experiment_receipts.duplicate_count + 1
        """, (
            context.call_id, context.requested_model, context.provider, context.deployment,
            context.response_id, context.response_model, status, elapsed_ms,
            Jsonb(context.usage) if context.usage is not None else None,
            context.retry_count, context.fallback_used, error_class,
        ))
        context.terminal_written = True


async def read_receipt(call_id: str) -> dict[str, Any] | None:
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL is required for experiment receipts")
    database_url = _psycopg_dsn(database_url)
    import psycopg
    async with await psycopg.AsyncConnection.connect(database_url, connect_timeout=5) as connection:
        await _ensure_receipt_table(connection)
        cursor = await connection.execute(
            "SELECT call_id, duplicate_count, requested_model, provider, deployment, response_id, "
            "response_model, terminal_status, latency_ms, usage, retry_count, fallback_used, "
            "error_class, created_at FROM subroute_experiment_receipts WHERE call_id = %s",
            (call_id,),
        )
        row = await cursor.fetchone()
    if row is None:
        return None
    keys = ("call_id", "duplicate_count", "requested_model", "provider", "deployment", "response_id",
            "response_model", "terminal_status", "latency_ms", "usage", "retry_count", "fallback_used",
            "error_class", "created_at")
    result = dict(zip(keys, row))
    if result["created_at"] is not None:
        result["created_at"] = result["created_at"].isoformat()
    return result
