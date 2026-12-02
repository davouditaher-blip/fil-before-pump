"""Bounded, read-only GMGN activity pagination/depth probe for ONE wallet and ONE chain."""
from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

WALLET = os.environ.get("PROBE_WALLET", "").strip()
CHAIN = os.environ.get("PROBE_CHAIN", "eth").strip().lower()
LIMIT = int(os.environ.get("PROBE_LIMIT", "50"))
MAX_PAGES = int(os.environ.get("PROBE_MAX_PAGES", "10"))
PAGE_SLEEP = float(os.environ.get("PROBE_PAGE_SLEEP", "0.4"))
CLI_TIMEOUT = int(os.environ.get("PROBE_CLI_TIMEOUT", "120"))
RESULT_PATH = Path(os.environ.get("PROBE_RESULT", "gmgn_depth_probe.json"))
GMGN_API_KEY = os.environ.get("GMGN_API_KEY", "")

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

def event_ts(row: dict[str, Any]) -> int:
    raw = row.get("trade_timestamp") or row.get("timestamp") or row.get("time") or 0
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return 0
    return value // 1000 if value > 10**12 else value

def event_id(row: dict[str, Any]) -> str:
    return str(row.get("transaction_hash") or row.get("tx_hash") or
               row.get("transactionHash") or row.get("txHash") or row.get("id") or "")

def side(row: dict[str, Any]) -> str:
    return str(row.get("side") or row.get("event_type") or row.get("type") or "").lower()

def parse_cli_json(stdout: str) -> dict[str, Any]:
    # gmgn-cli may print a neutralized-metadata notice before the JSON body.
    lines = [line for line in str(stdout or "").splitlines()
             if not line.lstrip().startswith("[gmgn-cli]")]
    cleaned = "\n".join(lines).strip()
    try:
        value = json.loads(cleaned)
        if isinstance(value, dict):
            return value
    except json.JSONDecodeError:
        pass
    # Some CLI builds append a short notice; recover a single complete JSON object.
    start = cleaned.find("{")
    if start >= 0:
        decoder = json.JSONDecoder()
        try:
            value, _ = decoder.raw_decode(cleaned[start:])
            if isinstance(value, dict):
                return value
        except json.JSONDecodeError:
            pass
    raise ValueError("GMGN CLI output did not contain a valid JSON object")

def unwrap_activity(obj: dict[str, Any]) -> tuple[list, str | None, dict]:
    body = obj.get("data") if isinstance(obj.get("data"), dict) else obj
    rows = None
    for key in ("activities", "list", "data"):
        if isinstance(body.get(key), list):
            rows = body[key]
            break
    if rows is None:
        raise ValueError("GMGN response has no activities/list array; refusing to count it as empty")
    pagination = body.get("pagination") if isinstance(body.get("pagination"), dict) else {}
    cursor = (body.get("next") or body.get("next_cursor") or body.get("nextCursor")
              or pagination.get("next") or pagination.get("next_cursor")
              or pagination.get("nextCursor"))
    return rows, (str(cursor) if cursor else None), pagination

def call_activity(chain: str, wallet: str, limit: int, cursor: str | None) -> dict[str, Any]:
    if not GMGN_API_KEY:
        raise RuntimeError("GMGN_API_KEY is not configured")
    cmd = ["npx", "--yes", "gmgn-cli", "portfolio", "activity",
           "--chain", chain, "--wallet", wallet, "--limit", str(limit),
           "--type", "buy", "--type", "sell", "--raw"]
    if cursor:
        cmd.extend(["--cursor", cursor])
    env = os.environ.copy()
    env["GMGN_API_KEY"] = GMGN_API_KEY
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=CLI_TIMEOUT)
    if proc.returncode:
        message = (proc.stderr or proc.stdout or "GMGN CLI failed")[-800:]
        raise RuntimeError(message)
    return parse_cli_json(proc.stdout)

def probe() -> dict[str, Any]:
    if not WALLET:
        raise ValueError("PROBE_WALLET is required")
    if CHAIN not in {"sol", "bsc", "base", "eth"}:
        raise ValueError("PROBE_CHAIN must be exactly one of sol, bsc, base, eth")
    if not 1 <= LIMIT <= 50:
        raise ValueError("PROBE_LIMIT must be between 1 and 50")
    if not 1 <= MAX_PAGES <= 10:
        raise ValueError("PROBE_MAX_PAGES must be between 1 and 10")

    started = now_iso()
    cursor = None
    seen_cursors: set[str] = set()
    seen_ids: set[str] = set()
    page_signatures: set[tuple] = set()
    stamps: list[int] = []
    result = {
        "chain": CHAIN, "wallet": WALLET, "started_at": started,
        "requests": 0, "pages": 0, "rows": 0, "rows_per_page": [],
        "buys": 0, "sells": 0, "other_sides": {},
        "rows_with_event_id": 0, "rows_with_timestamp": 0,
        "unique_event_ids": 0, "duplicate_event_ids": 0,
        "pagination_detected": False, "pagination_type": None,
        "cursor_followed_pages": 0, "pagination_verified": False,
        "pagination_exhausted": False, "earliest_event": None,
        "latest_event": None, "span_days": None, "stop_reason": None,
        "errors": [], "raw_pagination_sample": None,
    }

    for page_no in range(1, MAX_PAGES + 1):
        requested_cursor = cursor
        try:
            obj = call_activity(CHAIN, WALLET, LIMIT, cursor)
            result["requests"] += 1
            rows, next_cursor, pagination = unwrap_activity(obj)
        except Exception as exc:
            result["requests"] += 1
            message = str(exc)
            result["errors"].append({"page": page_no, "error": message})
            result["stop_reason"] = "rate_limited" if ("429" in message or "RATE_LIMIT" in message) else "request_error"
            break

        result["pages"] += 1
        if requested_cursor:
            result["cursor_followed_pages"] += 1
        result["rows_per_page"].append(len(rows))
        result["rows"] += len(rows)
        if result["raw_pagination_sample"] is None and pagination:
            result["raw_pagination_sample"] = pagination

        if not rows:
            result["pagination_exhausted"] = True
            result["stop_reason"] = "empty_page"
            break

        page_ids = []
        page_stamps = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            txid = event_id(row)
            if txid:
                result["rows_with_event_id"] += 1
                if txid in seen_ids:
                    result["duplicate_event_ids"] += 1
                else:
                    seen_ids.add(txid)
                page_ids.append(txid)
            ts = event_ts(row)
            if ts > 0:
                stamps.append(ts)
                page_stamps.append(ts)
                result["rows_with_timestamp"] += 1
            row_side = side(row)
            if row_side == "buy":
                result["buys"] += 1
            elif row_side == "sell":
                result["sells"] += 1
            else:
                result["other_sides"][row_side or "(empty)"] = result["other_sides"].get(row_side or "(empty)", 0) + 1

        signature = tuple(page_ids) if page_ids else (len(rows), min(page_stamps or [0]), max(page_stamps or [0]))
        if signature in page_signatures:
            result["stop_reason"] = "pagination_not_advancing"
            break
        page_signatures.add(signature)
        if requested_cursor and page_no > 1:
            result["pagination_verified"] = True

        if next_cursor:
            result["pagination_detected"] = True
            result["pagination_type"] = "cursor:next"
            if next_cursor in seen_cursors:
                result["stop_reason"] = "repeated_cursor"
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor
            if page_no < MAX_PAGES:
                time.sleep(PAGE_SLEEP)
                continue
            result["stop_reason"] = "max_pages_reached_with_more_data"
            break

        # No cursor means no further page is exposed. A short page is an
        # observed terminal page; a full page without cursor is NOT proof.
        if len(rows) < LIMIT:
            result["pagination_exhausted"] = True
            result["stop_reason"] = "short_final_page_no_cursor"
        else:
            result["stop_reason"] = "full_page_without_cursor_unverified"
        break

    if stamps:
        earliest, latest = min(stamps), max(stamps)
        result["earliest_event"] = datetime.fromtimestamp(earliest, timezone.utc).isoformat()
        result["latest_event"] = datetime.fromtimestamp(latest, timezone.utc).isoformat()
        result["span_days"] = round((latest - earliest) / 86400, 3)
    result["unique_event_ids"] = len(seen_ids)
    result["finished_at"] = now_iso()
    return {
        "probe": "gmgn_wallet_historical_depth",
        "wallet": WALLET, "chains_probed": [CHAIN],
        "requested_limit_per_page": LIMIT, "max_pages": MAX_PAGES,
        "started_at": started, "finished_at": now_iso(),
        "read_only": True, "orders_enabled": False, "writes_history": False,
        "totals": {key: result[key] for key in ("requests", "pages", "rows", "buys", "sells")},
        "max_span_days": result["span_days"],
        "earliest_event_any_chain": result["earliest_event"],
        "latest_event_any_chain": result["latest_event"],
        "pagination_detected_any_chain": result["pagination_detected"],
        "pagination_type_any_chain": [result["pagination_type"]] if result["pagination_type"] else [],
        "by_chain": {CHAIN: result},
    }

def main() -> int:
    try:
        report = probe()
    except Exception as exc:
        print(f"PROBE_CONFIG_ERROR: {exc}")
        return 2
    RESULT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["totals"], indent=2))
    print(f"max_span_days={report['max_span_days']}")
    print(f"earliest_event_any_chain={report['earliest_event_any_chain']}")
    print(f"pagination_detected={report['pagination_detected_any_chain']} types={report['pagination_type_any_chain']}")
    for chain, data in report["by_chain"].items():
        print(f"{chain}: pages={data['pages']} rows={data['rows']} buys={data['buys']} sells={data['sells']} "
              f"unique_ids={data['unique_event_ids']} duplicates={data['duplicate_event_ids']} stop={data['stop_reason']}")
        for error in data["errors"]:
            print(f"ERROR page={error['page']}: {error['error'][:200]}")
    print(f"RESULT={RESULT_PATH}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
