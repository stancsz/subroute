"""Join Spot Advisor dispatch journals to authenticated Subroute receipts."""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re

import httpx


def _is_subroute_dispatch(row: dict) -> bool:
    return ((row.get("event") == "dispatched" and row.get("executor_transport") == "subroute_responses")
            or (row.get("event") == "dispatch" and row.get("transport") == "gateway"))


def _is_finished(row: dict) -> bool:
    return row.get("event") == "finished"


def _journals(run: Path) -> list[Path]:
    return sorted(path for path in run.rglob("*.jsonl") if path.is_file())


def _read_rows(paths: list[Path]) -> tuple[dict[str, list[dict]], list[dict]]:
    grouped: dict[str, list[dict]] = {}
    malformed = []
    for path in paths:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                malformed.append({"journal": path.name, "line": number, "reason": "invalid_json"})
                continue
            if not isinstance(row, dict) or not isinstance(row.get("attempt_id"), str):
                continue
            grouped.setdefault(row["attempt_id"], []).append({**row, "_journal": path.name})
    return grouped, malformed


def check(run: Path, gateway: str, *, api_key: str | None = None, timeout: float = 10.0) -> dict:
    run = run.resolve(strict=True)
    paths = _journals(run)
    grouped, malformed = _read_rows(paths)
    calls = []
    for call_id, rows in grouped.items():
        dispatches = [row for row in rows if _is_subroute_dispatch(row)]
        if not dispatches:
            continue
        finished = [row for row in rows if _is_finished(row)]
        dispatch = dispatches[0]
        item = {"call_id": call_id, "journal": dispatch["_journal"],
                "requested_model": dispatch.get("requested_model"), "checks": [], "status": "fail"}
        if len(dispatches) != 1:
            item["checks"].append("dispatch_count")
        if len(finished) != 1:
            item["checks"].append("finished_count")
        if not re.fullmatch(r"[a-f0-9]{32}", call_id):
            item["checks"].append("invalid_call_id")
        if not isinstance(item["requested_model"], str) or not item["requested_model"]:
            item["checks"].append("missing_requested_model")
        if finished:
            client = finished[-1]
            item["client_status"] = client.get("status")
            item["client_model"] = client.get("model")
            item["client_response_id"] = client.get("request_id")
        calls.append(item)
    if not calls:
        return {"status": "fail", "checked_utc": datetime.now(UTC).isoformat(),
                "error": "no Subroute model dispatches found", "dispatch_count": 0, "calls": [],
                "malformed_journal_rows": malformed}

    base = gateway.rstrip("/")
    if not base.endswith("/v1"):
        base += "/v1"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    with httpx.Client(timeout=timeout, trust_env=False, headers=headers) as client:
        by_id = {item["call_id"]: item for item in calls}
        for call_id, item in by_id.items():
            if item["checks"]:
                continue
            try:
                response = client.get(f"{base}/experiment-receipts/{call_id}")
            except httpx.HTTPError as exc:
                item["checks"].append(f"receipt_http_{type(exc).__name__}")
                continue
            if response.status_code != 200:
                item["checks"].append(f"receipt_http_{response.status_code}")
                continue
            try:
                receipt = response.json()
            except ValueError:
                item["checks"].append("receipt_invalid_json")
                continue
            item["receipt"] = {key: receipt.get(key) for key in (
                "requested_model", "provider", "deployment", "response_id", "response_model",
                "terminal_status", "latency_ms", "usage", "retry_count", "fallback_used",
                "error_class", "duplicate_count",
            )}
            if receipt.get("call_id") != call_id:
                item["checks"].append("call_id_mismatch")
            if receipt.get("duplicate_count") != 0:
                item["checks"].append("duplicate_receipt")
            if receipt.get("requested_model") != item["requested_model"]:
                item["checks"].append("requested_model_mismatch")
            for key in ("provider", "deployment"):
                if not isinstance(receipt.get(key), str) or not receipt[key]:
                    item["checks"].append(f"missing_{key}")
            if type(receipt.get("latency_ms")) is not int or receipt["latency_ms"] < 0:
                item["checks"].append("invalid_latency")
            if receipt.get("retry_count") != 0 or receipt.get("fallback_used") is not False:
                item["checks"].append("retry_or_fallback_unresolved")
            finished_row = next((row for row in grouped[call_id] if _is_finished(row)), {})
            status = finished_row.get("status")
            terminal = receipt.get("terminal_status")
            if status in {"completed", "ok"}:
                if terminal != "completed":
                    item["checks"].append("terminal_status_mismatch")
                if not isinstance(finished_row.get("request_id"), str) or not finished_row["request_id"]:
                    item["checks"].append("missing_client_response_id")
                if receipt.get("response_model") != item["requested_model"]:
                    item["checks"].append("response_model_mismatch")
                if finished_row.get("model") != item["requested_model"]:
                    item["checks"].append("client_model_mismatch")
            elif terminal not in {"failed", "incomplete"}:
                item["checks"].append("missing_failure_terminal")
            elif terminal == "failed" and not isinstance(receipt.get("error_class"), str):
                item["checks"].append("missing_error_class")
            if finished_row.get("request_id") and receipt.get("response_id") != finished_row["request_id"]:
                item["checks"].append("response_id_mismatch")
            item["status"] = "pass" if not item["checks"] else "fail"

    failed = [item for item in calls if item["status"] != "pass"]
    return {"status": "pass" if not failed and not malformed else "fail",
            "checked_utc": datetime.now(UTC).isoformat(), "dispatch_count": len(calls),
            "joined_count": len(calls) - len(failed), "calls": calls,
            "malformed_journal_rows": malformed}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path, required=True, help="Spot Advisor run directory containing JSONL journals.")
    parser.add_argument("--gateway", required=True, help="Subroute gateway root or /v1 API base URL.")
    parser.add_argument("--output", type=Path, help="Receipt-check.json path; defaults to <run>/receipt-check.json.")
    parser.add_argument("--timeout", type=float, default=10.0)
    args = parser.parse_args()
    result = check(args.run, args.gateway, api_key=os.getenv("EXPERTS_API_KEY"), timeout=args.timeout)
    destination = args.output or args.run / "receipt-check.json"
    destination.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"status": result["status"], "dispatch_count": result["dispatch_count"],
                      "joined_count": result.get("joined_count", 0), "artifact": str(destination)}, ensure_ascii=False))
    return int(result["status"] != "pass")


if __name__ == "__main__":
    raise SystemExit(main())
