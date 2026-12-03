import json
import os
import subprocess
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import requests

import wallet_history_validation as whv

CMC_API_KEY = os.environ.get("CMC_API_KEY", "")
GMGN_API_KEY = os.environ.get("GMGN_API_KEY", "")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
HISTORY_FILE = Path("gmgn_wallet_history.json")
CHAINS = ("sol", "bsc", "base", "eth")


def run_gmgn(chain):
    """Fetch one chain's smart-money feed.

    Honors the run-scoped rate-limit state: once a limit has been seen, every
    later chain returns ``[]`` without issuing a request, so the scheduled
    layer cannot extend a ban by continuing to fire into it.
    """
    if is_provider_rate_limited():
        return []
    env = os.environ.copy()
    env["GMGN_API_KEY"] = GMGN_API_KEY
    cmd = ["npx", "--yes", "gmgn-cli", "track", "smartmoney",
           "--chain", chain, "--limit", "200", "--raw"]
    PROVIDER_STATE["requests_made"] = int(PROVIDER_STATE.get("requests_made", 0)) + 1
    try:
        p = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=90)
        if p.returncode != 0:
            detail = p.stderr or ""
            if detect_rate_limit(detail) or detect_rate_limit(p.stdout):
                _mark_rate_limited(detail)
                return []
            print(f"GMGN {chain} warning: {detail[-1000:]}")
            return []
        for line in reversed(p.stdout.strip().splitlines()):
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    rows = obj.get("list") or []
                    # gmgn-cli omits the chain on each row, but we know which
                    # chain was queried. Stamping it now lets newly persisted
                    # history attribute trades to a chain instead of relying on
                    # a symbol-only join. Previously stored rows are left
                    # exactly as they are.
                    if isinstance(rows, list):
                        for row in rows:
                            if isinstance(row, dict) and not row.get("chain"):
                                row["chain"] = chain
                    return rows
            except json.JSONDecodeError:
                pass
    except Exception as e:
        print(f"GMGN {chain} warning: {e}")
    return []


def get_cmc():
    if not CMC_API_KEY:
        return {}
    r = requests.get(
        "https://pro-api.coinmarketcap.com/v1/cryptocurrency/listings/latest",
        params={"start": 1, "limit": 300, "convert": "USD"},
        headers={"X-CMC_PRO_API_KEY": CMC_API_KEY, "Accepts": "application/json"},
        timeout=60,
    )
    r.raise_for_status()
    return {str(x.get("symbol") or "").upper(): x for x in r.json().get("data", [])}


BACKFILL_ARCHIVE_DIR = Path("wallet_archive/raw/gmgn/activity")


def _backfill_record_to_history(record, chain, wallet, fetched_at=0):
    """Translate a completed raw GMGN activity row into the canonical wallet-history schema."""
    if not isinstance(record, dict):
        return None
    token = record.get("token") if isinstance(record.get("token"), dict) else {}
    base_token = record.get("base_token") if isinstance(record.get("base_token"), dict) else {}
    address = (
        record.get("base_address") or record.get("token_address")
        or record.get("address") or token.get("address")
        or base_token.get("address") or ""
    )
    symbol = (
        record.get("base_token_symbol") or base_token.get("symbol")
        or token.get("symbol") or record.get("token_symbol")
        or record.get("symbol") or "?"
    )
    trade_time = (
        record.get("trade_timestamp") or record.get("timestamp")
        or record.get("block_timestamp") or record.get("time") or 0
    )
    try:
        trade_time = int(float(trade_time))
    except (TypeError, ValueError):
        try:
            trade_time = int(datetime.fromisoformat(str(trade_time).replace("Z", "+00:00")).timestamp())
        except (TypeError, ValueError, OverflowError):
            return None
    if trade_time > 10**12:
        trade_time //= 1000
    side = str(record.get("side") or record.get("event_type") or record.get("type") or "").lower()
    if not address or side not in ("buy", "sell") or trade_time <= 0:
        return None
    tx = (
        record.get("transaction_hash") or record.get("tx_hash")
        or record.get("transactionHash") or record.get("txHash") or record.get("id") or ""
    )
    maker_info = record.get("maker_info") if isinstance(record.get("maker_info"), dict) else {}
    tags = record.get("maker_tags") or maker_info.get("tags") or []
    price = (
        record.get("price_usd") or record.get("price")
        or record.get("priceUsd") or record.get("execution_price")
        or record.get("avg_price") or record.get("token_price") or 0
    )
    amount = (
        record.get("amount_usd") or record.get("usd_value")
        or record.get("usd") or record.get("value_usd") or 0
    )
    try:
        price = float(price or 0)
        amount = float(amount or 0)
        price_change = float(record.get("price_change") or 0)
        peak_multiple = float(record.get("peak_multiple") or record.get("price_change") or 0)
    except (TypeError, ValueError):
        return None
    row_chain = str(record.get("chain") or chain).lower()
    if row_chain in ("eth", "ethereum", "bsc", "bnb", "base"):
        address = str(address).lower()
    return {
        "timestamp": int(fetched_at or trade_time),
        "trade_timestamp": trade_time,
        "transaction_hash": str(tx),
        "chain": row_chain,
        "address": str(address),
        "symbol": str(symbol or "?").upper(),
        "side": side,
        "amount_usd": amount,
        "price_usd": price,
        "price_change": price_change,
        "peak_multiple": peak_multiple,
        "is_open_or_close": record.get("is_open_or_close"),
        "maker_tags": tags if isinstance(tags, list) else [],
    }


def _merge_backfill_archives(history, archive_dir=None):
    """Merge only fully completed Backfill archives into canonical wallet history."""
    root = Path(archive_dir or BACKFILL_ARCHIVE_DIR)
    if not root.exists():
        return history
    indexed = {}
    for wallet, rows in (history or {}).items():
        key = whv.wallet_identity(wallet)
        if not key:
            continue
        bucket = indexed.setdefault(key, {})
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            identity = whv.history_event_identity(key, row)
            if identity in bucket:
                bucket[identity] = whv.merge_history_record(bucket[identity], row)
            else:
                bucket[identity] = dict(row)
    for archive in sorted(root.glob("*.json")):
        if archive.name.endswith((".partial.json", ".status.json")):
            continue
        status_path = archive.with_name(archive.stem + ".status.json")
        try:
            status = json.loads(status_path.read_text(encoding="utf-8"))
            if status.get("status") != "complete":
                continue
            payload = json.loads(archive.read_text(encoding="utf-8"))
            wallet = whv.wallet_identity(payload.get("wallet"))
            chain = str(payload.get("chain") or "").lower()
            records = payload.get("records")
            if not wallet or chain not in CHAINS or not isinstance(records, list):
                continue
            fetched_at = int(payload.get("fetched_at") or 0)
        except (OSError, ValueError, TypeError):
            print(f"GMGN Backfill archive skipped (unreadable or incomplete): {archive.name}")
            continue
        bucket = indexed.setdefault(wallet, {})
        for raw in records:
            row = _backfill_record_to_history(raw, chain, wallet, fetched_at)
            if row is None:
                continue
            identity = whv.history_event_identity(wallet, row)
            if identity in bucket:
                bucket[identity] = whv.merge_history_record(bucket[identity], row)
            else:
                bucket[identity] = row
    merged = {}
    for wallet, events in indexed.items():
        merged[wallet] = sorted(
            events.values(),
            key=lambda row: whv.event_ts(row),
        )
    return merged


def load_history(include_backfill=True, backfill_dir=None):
    history = {}
    if HISTORY_FILE.exists():
        try:
            loaded = json.loads(HISTORY_FILE.read_text())
            if isinstance(loaded, dict):
                history = loaded
        except Exception as exc:
            print(f"GMGN history warning: {exc}")
    if include_backfill:
        history = _merge_backfill_archives(history, backfill_dir)
    return history


def save_history(history):
    HISTORY_FILE.write_text(json.dumps(history, indent=2))


def with_chain_context(rows, requested_chain):
    """Attach the chain requested from GMGN when the provider omits it."""
    result = []
    for raw in rows or []:
        if not isinstance(raw, dict):
            continue
        row = dict(raw)
        if not row.get("chain"):
            row["chain"] = requested_chain
        result.append(row)
    return result


def build_signals(trades):
    by_token = defaultdict(list)
    for t in trades:
        address = t.get("base_address")
        if address:
            by_token[(t.get("chain", ""), address)].append(t)

    rows = []
    for (chain, address), items in by_token.items():
        buys = [x for x in items if str(x.get("side", "")).lower() == "buy"]
        sells = [x for x in items if str(x.get("side", "")).lower() == "sell"]
        wallets = {x.get("maker") for x in buys if x.get("maker")}
        opens = sum(1 for x in buys if str(x.get("is_open_or_close")) == "0")
        buy_usd = sum(float(x.get("amount_usd") or 0) for x in buys)
        latest = max(items, key=lambda x: int(x.get("timestamp") or 0))
        latest_side = str(latest.get("side") or "").lower()
        symbol = ((latest.get("base_token") or {}).get("symbol") or "?")
        tags = set()
        for x in buys:
            tags.update((x.get("maker_info") or {}).get("tags") or [])

        score = 0
        reasons = []
        if buys:
            score += 10
            reasons.append("smart-money buy")
        if len(wallets) >= 3:
            score += 18
            reasons.append("3+ smart-money wallets")
        elif len(wallets) == 2:
            score += 10
            reasons.append("2-wallet convergence")
        if opens:
            score += min(12, opens * 4)
            reasons.append("position opens")
        if buy_usd >= 10000:
            score += 8
            reasons.append("large aggregate buy")
        elif buy_usd >= 2500:
            score += 4
            reasons.append(">$2.5k aggregate buy")
        if "smart_degen" in tags:
            score += 4
            reasons.append("smart_degen tag")
        if sells and not buys:
            score -= 8
            reasons.append("recent smart-money selling")

        rows.append({
            "chain": chain, "address": address, "symbol": symbol,
            "score": score, "wallets": sorted(wallets),
            "buy_count": len(buys), "sell_count": len(sells),
            "opens": opens, "buy_usd": buy_usd,
            "latest_ts": int(latest.get("timestamp") or 0),
            "latest_side": latest_side,
            "position_status": (
                "🟢 خرید و نگهداری محتمل" if latest_side == "buy" and buys else
                "🟡 فروش جزئی" if latest_side == "sell" and len(sells) < len(buys) else
                "🔴 خروج/توزیع" if latest_side == "sell" and sells else
                "⚪ نامشخص"
            ),
            "reasons": reasons,
        })
    return rows


def update_history(trades, history):
    """Persist one record per GMGN transaction and keep its latest price_change.

    GMGN's price_change is the current-price / entry-price ratio. That lets us
    measure whether a wallet's earlier buy subsequently became a 2x+ move.
    """
    now = int(datetime.now(timezone.utc).timestamp())
    for t in trades:
        wallet = t.get("maker")
        address = t.get("base_address")
        tx = t.get("transaction_hash") or t.get("id")
        # Store under one canonical key so a checksummed address and its
        # lowercase form can never become two half-histories for one wallet.
        # The original casing is preserved on the row itself.
        wallet = whv.wallet_identity(wallet)
        if not wallet or not address:
            continue

        trade_ts = int(t.get("timestamp") or now)
        symbol = ((t.get("base_token") or {}).get("symbol") or "?").upper()
        multiple = float(t.get("price_change") or 0)
        row = {
            "timestamp": now,
            "trade_timestamp": trade_ts,
            "transaction_hash": tx or "",
            "chain": t.get("chain") or "",
            "address": address,
            "symbol": symbol,
            "side": str(t.get("side") or "").lower(),
            "amount_usd": float(t.get("amount_usd") or 0),
            "price_usd": float(t.get("price_usd") or 0),
            "price_change": multiple,
            "peak_multiple": multiple,
            "first_1_2x_timestamp": now if multiple >= 1.2 else 0,
            "first_1_5x_timestamp": now if multiple >= 1.5 else 0,
            "first_2x_timestamp": now if multiple >= 2.0 else 0,
            "is_open_or_close": t.get("is_open_or_close"),
            "maker_tags": (t.get("maker_info") or {}).get("tags") or [],
        }
        bucket = history.setdefault(wallet, [])

        # Update the same transaction instead of appending a duplicate every
        # 30 minutes. This is important because price_change evolves over time.
        match = None
        if tx:
            for existing in bucket:
                if existing.get("transaction_hash") == tx:
                    match = existing
                    break
        if match is None and not tx:
            for existing in bucket:
                if (
                    existing.get("trade_timestamp") == trade_ts
                    and existing.get("chain") == row["chain"]
                    and existing.get("address") == address
                    and existing.get("side") == row["side"]
                    and abs(float(existing.get("amount_usd") or 0) - row["amount_usd"]) < 0.01
                    and abs(float(existing.get("price_usd") or 0) - row["price_usd"]) < 1e-12
                ):
                    match = existing
                    break
        if match is None:
            bucket.append(row)
        else:
            old_peak = float(match.get("peak_multiple") or match.get("price_change") or 0)
            old_12 = int(match.get("first_1_2x_timestamp") or 0)
            old_15 = int(match.get("first_1_5x_timestamp") or 0)
            old_2x = int(match.get("first_2x_timestamp") or 0)
            match.update(row)
            match["peak_multiple"] = max(old_peak, multiple)
            match["first_1_2x_timestamp"] = old_12 or (now if multiple >= 1.2 else 0)
            match["first_1_5x_timestamp"] = old_15 or (now if multiple >= 1.5 else 0)
            match["first_2x_timestamp"] = old_2x or (now if multiple >= 2.0 else 0)

        # Never erase a previously collected history because a transient
        # GMGN/API response returned zero trades on this run.
        if not trades:
            return
        # Keep every collected record, oldest included.
        #
        # This used to end in ``[-1000:]``, which silently discarded the
        # OLDEST rows of any wallet that crossed 1000 records. For a historical
        # archive that is the worst possible direction to lose data: the
        # earliest entries are exactly the ones a forward-return reconstruction
        # needs, and a backfill deep enough to reach 2000 rows per wallet would
        # have quietly erased its own history. No artificial per-wallet cap is
        # applied here. Depth is bounded instead by the provider's real history
        # and by the append-only archive under ``wallet_archive/``; this in-memory
        # dict stays the working set for the live report.
        history[wallet] = sorted(
            bucket,
            key=lambda x: int(x.get("trade_timestamp") or x.get("timestamp") or 0)
        )



def detect_rate_limit(text):
    """Detect a GMGN rate-limit / ban response in CLI output.

    GMGN signals this in several equivalent shapes, all of which have been seen
    in this project's own Actions logs:

        "code=429 error=RATE_LIMIT_EXCEEDED"
        "code=429 error=RATE_LIMIT_BANNED"
        "HTTP 429 ... IP is temporarily banned ... repeated requests can
         extend the ban by 5s up to 5 minutes"

    A rate limit is not a transient blip. The provider states that retrying
    during a ban *extends* it, so a retry loop converts a short limit into a
    long one. It is therefore treated as a terminal, run-scoped condition.
    """
    if not text:
        return False
    lowered = str(text).lower()
    if "rate_limit" in lowered or "rate limit" in lowered:
        return True
    if "429" in lowered:
        return True
    # Chinese-language variant of the same plan limit.
    return "限频" in str(text) or "频率" in str(text)


# Run-scoped provider state. Once a rate limit is seen, no further GMGN request
# is issued for the rest of the process, and every consumer that would
# otherwise read an empty result knows the data is UNAVAILABLE rather than
# genuinely empty.
PROVIDER_STATE = {
    "rate_limited": False,
    "reason": None,
    "detail": None,
    "at": None,
    "requests_made": 0,
}


def provider_state():
    """Snapshot of the current GMGN provider state."""
    return dict(PROVIDER_STATE)


def is_provider_rate_limited():
    return bool(PROVIDER_STATE.get("rate_limited"))


def _mark_rate_limited(detail, at=None):
    now = at or datetime.now(timezone.utc).isoformat()
    PROVIDER_STATE["rate_limited"] = True
    PROVIDER_STATE["detail"] = str(detail)[-600:]
    PROVIDER_STATE["at"] = now
    if not PROVIDER_STATE.get("reason"):
        PROVIDER_STATE["reason"] = "RATE_LIMITED"
    print(f"GMGN RATE LIMIT — stopping GMGN requests for this run: {detail[-200:]}")
    return {}


def run_gmgn_cli(args, timeout=60):
    """Run one gmgn-cli call.

    A confirmed rate limit is a HARD STOP for the whole run: it records the
    state, and every later call short-circuits to ``{}`` without touching the
    network, so the run cannot extend the ban by retrying into it. The return
    type stays a plain dict because external callers
    (``wallet_radar.holdings``, ``scanner``) index into it directly.
    """
    if is_provider_rate_limited():
        return {}

    env = os.environ.copy()
    env["GMGN_API_KEY"] = GMGN_API_KEY
    cmd = ["npx", "--yes", "gmgn-cli", *args, "--raw"]
    PROVIDER_STATE["requests_made"] = int(PROVIDER_STATE.get("requests_made", 0)) + 1
    try:
        p = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout)
        if p.returncode != 0:
            detail = p.stderr or ""
            if detect_rate_limit(detail) or detect_rate_limit(p.stdout):
                return _mark_rate_limited(f"portfolio activity/cli: {detail}", at=None)
            print(f"GMGN CLI warning: {detail[-800:]}")
            return {}
        for line in reversed(p.stdout.strip().splitlines()):
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    if detect_rate_limit(json.dumps(obj, ensure_ascii=False)):
                        return _mark_rate_limited("rate limit in CLI response body")
                    return obj
            except json.JSONDecodeError:
                pass
    except Exception as e:
        print(f"GMGN CLI warning: {e}")
    return {}


# Fan-out budget: candidate signals * wallets per signal is unbounded, and each
# pair issues a portfolio_activity call. There is NO per-wallet page cap:
# follow the provider's cursor until it explicitly signals the end. The
# run-wide request budget and pacing remain to protect the metered GMGN plan.
ACTIVITY_CALL_BUDGET = 300
ACTIVITY_CALL_PACING_SECONDS = 0.5
_ACTIVITY_CALLS = {"count": 0, "exhausted": False}


def activity_call_count():
    return int(_ACTIVITY_CALLS.get("count", 0))


def activity_budget_exhausted():
    return bool(_ACTIVITY_CALLS.get("exhausted"))


def portfolio_activity(chain, wallet, limit=200):
    """Fetch cursor pages to provider completion; 429 halts further calls for this run."""
    if is_provider_rate_limited() or chain not in CHAINS or not wallet:
        return []
    collected = []
    cursor = None
    seen_cursors = set()
    complete = False
    while True:
        if activity_budget_exhausted():
            break
        if int(_ACTIVITY_CALLS.get("count", 0)) >= ACTIVITY_CALL_BUDGET:
            _ACTIVITY_CALLS["exhausted"] = True
            print(f"GMGN ACTIVITY BUDGET: hit {ACTIVITY_CALL_BUDGET} page calls for this run; further calls skipped.")
            break
        _ACTIVITY_CALLS["count"] = int(_ACTIVITY_CALLS.get("count", 0)) + 1
        time.sleep(ACTIVITY_CALL_PACING_SECONDS)
        args = [
            "portfolio", "activity", "--chain", chain, "--wallet", wallet,
            "--limit", str(limit), "--type", "buy", "--type", "sell"
        ]
        if cursor:
            args.extend(["--cursor", cursor])
        obj = run_gmgn_cli(args, timeout=75)
        if not isinstance(obj, dict) or not obj:
            break

        data = obj.get("activities")
        if data is None:
            data = obj.get("list")
        if data is None:
            data = obj.get("data")
        nested = data if isinstance(data, dict) else {}
        if isinstance(data, dict):
            data = nested.get("activities")
            if data is None:
                data = nested.get("list")
            if data is None:
                data = nested.get("data")
        if not isinstance(data, list):
            print(f"GMGN ACTIVITY: invalid activity-list response for {chain}; falling back to stored history.")
            break

        collected.extend(data)
        pagination = obj.get("pagination") if isinstance(obj.get("pagination"), dict) else {}
        if not pagination and isinstance(nested.get("pagination"), dict):
            pagination = nested["pagination"]
        next_cursor = (
            obj.get("next") or obj.get("next_cursor") or obj.get("nextCursor")
            or obj.get("next_page_token") or pagination.get("next")
            or pagination.get("next_cursor") or pagination.get("nextCursor")
            or nested.get("next") or nested.get("next_cursor") or nested.get("nextCursor")
        )
        has_more = obj.get("has_more")
        if has_more is None:
            has_more = pagination.get("has_more")
        is_last = obj.get("is_last_page")
        if is_last is None:
            is_last = pagination.get("is_last_page")

        if is_last is True or has_more is False:
            complete = True
            break
        if next_cursor:
            next_cursor = str(next_cursor)
            if next_cursor in seen_cursors:
                print(f"GMGN ACTIVITY: repeated cursor for {chain}; discarding incomplete live window.")
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor
            continue
        if len(data) < limit:
            complete = True
            break
        print(f"GMGN ACTIVITY: full page without next cursor for {chain}; discarding incomplete live window.")
        break

    if not complete:
        if collected:
            print(f"GMGN ACTIVITY: incomplete cursor window for {chain}; using stored history instead of partial live rows.")
        return []
    return collected


def token_kline(chain, address, start_ts, end_ts):
    if chain not in CHAINS or not address or not start_ts or not end_ts or end_ts <= start_ts:
        return []
    obj = run_gmgn_cli([
        "market", "kline", "--chain", chain, "--address", address,
        "--resolution", "4h", "--from", str(int(start_ts)), "--to", str(int(end_ts))
    ], timeout=75)
    data = obj.get("list") or obj.get("data") or []
    return data if isinstance(data, list) else []


def _num(*values):
    for v in values:
        try:
            if v is not None and str(v) != "":
                return float(v)
        except (TypeError, ValueError):
            pass
    return 0.0


def _offline_profile_fields(profile, chain):
    """Adapt a stored-history profile to the shape this layer already emits.

    ``analyze_wallet_activity`` returns ``all_examples`` keyed by ``timestamp``
    and ``recent_examples`` keyed by ``peak_multiple``; the Telegram report and
    the cluster/reputation readers both depend on those names, so the offline
    path maps onto the same contract instead of publishing a second schema.
    """
    def _example(record):
        item = dict(record)
        item["timestamp"] = record.get("entry_timestamp") or record.get("timestamp")
        item["multiple"] = record.get("peak_multiple")
        return item

    return {
        "wallet": profile.get("wallet"),
        "chain": chain,
        "history_class": profile.get("history_class"),
        "evidence_source": profile.get("evidence_source"),
        "opportunities": profile.get("opportunities", 0),
        "observed_opportunities": profile.get("observed_opportunities", 0),
        "unknown_opportunities": profile.get("unknown_opportunities", 0),
        "successful_pre_pump_entries": profile.get("successful_pre_pump_entries", 0),
        "pre_pump_win_rate": profile.get("pre_pump_win_rate"),
        "entries_with_exit": profile.get("entries_with_exit", 0),
        "entries_holding": profile.get("entries_holding", 0),
        "criteria": profile.get("criteria", {}),
        "proven": bool(profile.get("proven")),
        "recent_examples": [_example(x) for x in profile.get("recent_examples", [])],
        "all_examples": [_example(x) for x in profile.get("all_examples", [])],
    }


def analyze_wallet_activity(chain, wallet, activity, kline_cache, now_ts, stored_rows=None):
    """Measure real historical entries; UNKNOWN is never converted to 0%.

    ``activity`` is the live ``gmgn portfolio activity`` payload. When the
    provider returns nothing (missing key, timeout, rate limit, or a wallet the
    activity endpoint does not cover) that is a *provider availability* fault,
    not a statement about the wallet. Falling straight through to
    ``opportunities=0`` reported every such wallet as unproven and produced
    "historical proof not yet established" / "سابقه کافی نیست" even though the
    repository already stores that wallet's history in
    ``gmgn_wallet_history.json``.

    ``stored_rows`` supplies that offline evidence. The reconstruction runs on
    canonical chain+contract identity, computes a real post-entry peak/exit,
    and keeps unobservable windows as UNKNOWN rather than as 0% performance.
    Live 4h klines are still preferred when they are available, because they
    are a denser observation series than the wallet's own later trades.
    """
    live = list(activity or [])

    buys = []
    for r in live:
        side = str(r.get("side") or r.get("type") or "").lower()
        if side != "buy":
            continue
        ts = int(_num(r.get("timestamp"), r.get("block_timestamp"), r.get("time")))
        if not ts or ts < now_ts - 180 * 86400:
            continue
        address = r.get("base_address") or r.get("token_address") or r.get("address")
        if not address:
            continue
        symbol = str(r.get("base_token_symbol") or ((r.get("base_token") or {}).get("symbol"))
                     or r.get("symbol") or "?").upper()
        price = _num(r.get("price_usd"), r.get("price"), r.get("execution_price"),
                     r.get("avg_price"), r.get("token_price"))
        buys.append({
            "chain": chain, "address": address, "symbol": symbol,
            "timestamp": ts, "price": price,
            "amount_usd": _num(r.get("amount_usd"), r.get("usd_value"), r.get("amount"))
        })

    # Always reconstruct the completed Backfill/canonical history, not only
    # when the live endpoint is empty. The two sources cover different windows.
    offline = (
        whv.reconstruct_wallet(wallet, stored_rows, chain=chain)
        if stored_rows else None
    )
    if not buys and offline:
        return _offline_profile_fields(offline, chain)

    grouped = defaultdict(list)
    for row in buys:
        grouped[(row["chain"], row["address"], row["symbol"])].append(row)

    opportunities = []
    for _, rows in grouped.items():
        rows.sort(key=lambda x: x["timestamp"])
        first = rows[0]
        if first["price"] <= 0:
            # No entry price: this is an UNKNOWN, never a 0% outcome.
            opportunities.append({
                **first, "status": "unknown", "outcome": whv.OUTCOME_UNKNOWN,
                "peak_multiple": None, "peak_timestamp": 0, "days_to_peak": None,
                "observation_complete": False,
            })
            continue

        end_ts = min(now_ts, first["timestamp"] + 14 * 86400)
        cache_key = (first["chain"], first["address"], first["timestamp"] // 3600, end_ts // 3600)
        if cache_key not in kline_cache:
            kline_cache[cache_key] = token_kline(
                first["chain"], first["address"], first["timestamp"], end_ts
            )
        candles = kline_cache.get(cache_key) or []

        peak = first["price"]
        peak_ts = 0
        for candle in candles:
            ts = int(_num(candle.get("time"), candle.get("timestamp")))
            if ts < first["timestamp"]:
                continue
            high = _num(candle.get("high"), candle.get("close"))
            if high > peak:
                peak, peak_ts = high, ts

        if not candles:
            status, multiple = "unknown", None
        else:
            multiple = peak / first["price"] if first["price"] > 0 else None
            status = "success" if multiple is not None and multiple >= 2.0 else "observed_no_2x"

        opportunities.append({
            **first, "status": status, "outcome": status,
            "observation_complete": bool(candles),
            "peak_multiple": round(multiple, 3) if multiple is not None else None,
            "peak_timestamp": peak_ts,
            "days_to_peak": round((peak_ts - first["timestamp"]) / 86400.0, 2) if peak_ts else None
        })

    # Merge Backfill outcomes with live-kline outcomes by the actual entry
    # event. Live klines replace an offline estimate for the same entry when
    # available; distinct later entries remain distinct observations.
    combined = {}
    for entry in (offline or {}).get("entries", []):
        item = dict(entry)
        item["timestamp"] = int(entry.get("entry_timestamp") or 0)
        item["price"] = _num(entry.get("entry_price"))
        item["status"] = entry.get("outcome", whv.OUTCOME_UNKNOWN)
        item["outcome"] = entry.get("outcome", whv.OUTCOME_UNKNOWN)
        item["peak_timestamp"] = int(entry.get("peak_timestamp") or 0)
        key = (str(item.get("chain") or chain), str(item.get("address") or ""), item["timestamp"])
        combined[key] = item
    for item in opportunities:
        key = (str(item.get("chain") or chain), str(item.get("address") or ""), int(item.get("timestamp") or 0))
        previous = combined.get(key)
        if previous is None or item.get("observation_complete"):
            combined[key] = {**(previous or {}), **item}
    opportunities = list(combined.values())

    # One PROVEN threshold for both evidence sources. Live and Backfill
    # observations are classified together with the same strict threshold.
    history_class, observed, successes, unknown, win_rate = whv.classify(opportunities)
    return {
        "wallet": wallet, "chain": chain,
        "history_class": history_class,
        "evidence_source": (
            "LIVE_GMGN_ACTIVITY+OFFLINE_BACKFILL"
            if offline else "LIVE_GMGN_ACTIVITY"
        ),
        "opportunities": len(opportunities),
        "observed_opportunities": len(observed),
        "unknown_opportunities": len(unknown),
        "successful_pre_pump_entries": len(successes),
        "pre_pump_win_rate": win_rate,
        "entries_with_exit": sum(1 for x in opportunities if x.get("exit_timestamp")),
        "entries_holding": sum(
            1 for x in opportunities
            if not x.get("exit_timestamp") and x.get("outcome") != whv.OUTCOME_UNKNOWN
        ),
        "criteria": {
            "min_observed_entries": whv.MIN_OBSERVED_ENTRIES,
            "min_win_rate_pct": whv.MIN_WIN_RATE_PCT,
            "min_successful_entries": whv.MIN_SUCCESSFUL_ENTRIES,
            "target_multiple": whv.TARGET_MULTIPLE,
        },
        "proven": history_class == whv.PROVEN,
        "recent_examples": sorted(successes, key=lambda x: x.get("peak_multiple") or 0, reverse=True)[:5],
        "all_examples": sorted(
            opportunities,
            key=lambda x: int(x.get("timestamp") or x.get("entry_timestamp") or 0),
            reverse=True,
        )[:12],
    }



def cross_asset_wallets(history, address, chain):
    out = []
    for wallet, rows in history.items():
        assets = {(r.get("chain"), r.get("address")) for r in rows if r.get("address")}
        if (chain, address) in assets and len(assets) >= 2:
            out.append(wallet)
    return out


def wallet_track_profile(history, wallet, current_symbol, current_trade_ts):
    """Measure unique pre-pump entry opportunities for a wallet.

    One opportunity = one unique prior asset where the wallet's earliest
    recorded buy was still early (entry multiple <= 1.15x) and the asset has
    at least 24h of observed history. Success = that early entry later reached
    2x+. This avoids counting repeated GMGN snapshots/transactions as separate
    opportunities.
    """
    rows = whv.rows_for_wallet(history, wallet)
    current_ts = int(current_trade_ts or 0)
    now = int(datetime.now(timezone.utc).timestamp())

    prior = []
    for r in rows:
        if str(r.get("side") or "").lower() != "buy":
            continue
        if str(r.get("symbol") or "").upper() == str(current_symbol or "").upper():
            continue
        ts = int(r.get("trade_timestamp") or r.get("timestamp") or 0)
        if ts and ts < current_ts:
            prior.append(r)

    # Collapse repeated observations/transactions for the same asset.
    grouped = defaultdict(list)
    for r in prior:
        key = (
            str(r.get("chain") or ""),
            str(r.get("address") or ""),
            str(r.get("symbol") or "").upper(),
        )
        grouped[key].append(r)

    opportunities = []
    for key, asset_rows in grouped.items():
        asset_rows.sort(
            key=lambda r: int(r.get("trade_timestamp") or r.get("timestamp") or 0)
        )
        first = asset_rows[0]
        entry_ts = int(first.get("trade_timestamp") or first.get("timestamp") or 0)
        if not entry_ts:
            continue

        # The first GMGN observation is our best available proxy for whether
        # the wallet entered before the move. Keep a small early-entry window.
        entry_multiple = float(first.get("price_change") or 0)
        if entry_multiple <= 0:
            entry_multiple = 1.0

        age_days = max(0.0, (now - entry_ts) / 86400.0)
        if age_days < 1.0:
            continue

        peak = max(
            [float(x.get("peak_multiple") or x.get("price_change") or 0) for x in asset_rows]
            + [entry_multiple]
        )
        first_2x = 0
        for x in asset_rows:
            ts2 = int(x.get("first_2x_timestamp") or 0)
            if ts2 and (not first_2x or ts2 < first_2x):
                first_2x = ts2

        # If the earliest observation was already above 1.15x, this is not
        # counted as a pre-pump opportunity even if it later reached 2x+.
        if entry_multiple > 1.15:
            continue

        move_days = max(0.0, (first_2x - entry_ts) / 86400.0) if first_2x else None
        success = peak >= 2.0
        recency_weight = max(0.2, min(1.0, 1.0 - age_days / 180.0))

        opportunities.append({
            "symbol": first.get("symbol"),
            "multiple": peak,
            "entry_multiple": round(entry_multiple, 3),
            "age_days": round(age_days, 1),
            "move_days": round(move_days, 2) if move_days is not None else None,
            "recency_weight": round(recency_weight, 2),
            "timestamp": entry_ts,
            "success": success,
        })

    successes = [x for x in opportunities if x["success"]]
    recent = [x for x in successes if 1.0 <= x["age_days"] <= 14.0]
    fast = [x for x in successes if x["move_days"] is not None and x["move_days"] <= 7.0]
    weighted_success = sum(x["recency_weight"] for x in successes)
    weighted_total = sum(x["recency_weight"] for x in opportunities)
    weighted_rate = (weighted_success / weighted_total * 100.0) if weighted_total else 0.0

    examples = sorted(
        recent or successes,
        key=lambda x: (x["multiple"], x["move_days"] if x["move_days"] is not None else 9999),
        reverse=True,
    )[:5]

    return {
        "wallet": wallet,
        # Legacy field kept for compatibility, but now it means actual
        # pre-pump opportunities rather than raw transaction rows.
        "prior_buys": len(opportunities),
        "raw_prior_rows": len(prior),
        "pre_pump_opportunities": len(opportunities),
        "successful_prior_buys": len(successes),
        "successful_pre_pump_entries": len(successes),
        "recent_successful_buys": len(recent),
        "fast_successful_buys": len(fast),
        "weighted_win_rate": round(weighted_rate, 1),
        "pre_pump_win_rate": round((len(successes) / len(opportunities) * 100.0), 1) if opportunities else 0.0,
        "recent_examples": examples,
        "repeatable": len(successes) >= 2,
        "proven": bool(successes),
    }

def current_wallet_entry(history, wallet, symbol, trade_ts):
    rows = history.get(wallet, [])
    matches = [
        r for r in rows
        if str(r.get("side") or "").lower() == "buy"
        and str(r.get("symbol") or "").upper() == str(symbol or "").upper()
        and int(r.get("trade_timestamp") or r.get("timestamp") or 0) == int(trade_ts or 0)
    ]
    if not matches:
        return {}
    return max(matches, key=lambda r: float(r.get("price_change") or 0))


def send_telegram(message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print(message)
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    for i in range(0, len(message), 3900):
        requests.post(url, data={"chat_id": TELEGRAM_CHAT_ID, "text": message[i:i+3900]}, timeout=30).raise_for_status()


def main():
    if not GMGN_API_KEY:
        raise SystemExit("GMGN_API_KEY is not configured.")

    trades = []
    for chain in CHAINS:
        rows = with_chain_context(run_gmgn(chain), chain)
        print(f"GMGN {chain}: {len(rows)} records")
        trades.extend(rows)
        time.sleep(0.25)

    if not trades:
        if is_provider_rate_limited():
            send_telegram(
                "🐋 GMGN SMART MONEY LAYER\n\n"
                "⚠️ DATA UNAVAILABLE / RATE LIMITED\n"
                "GMGN rejected requests with HTTP 429 (rate limit / temporary ban). "
                "No Smart Money feed could be fetched this run.\n"
                "This is a provider availability state, not a market signal, and it "
                "is NOT reported as zero wallets.\n"
                f"Detected at: {PROVIDER_STATE.get('at') or 'unknown'}\n"
                f"Requests attempted this run: {PROVIDER_STATE.get('requests_made', 0)}"
            )
            print("RATE LIMITED: no Smart Money feed available this run.")
            return
        send_telegram("🐋 GMGN SMART MONEY LAYER\n\nNo Smart Money trade records returned.")
        return

    signals = build_signals(trades)
    history = load_history()
    update_history(trades, history)
    cmc = get_cmc()

    # Exclude non-crypto assets before Smart Money scoring. GMGN can return
    # tokenized stocks, gold-backed assets and stablecoins outside the CMC
    # futures universe used by Fil Before Pump.
    stable_symbols = {
        "USDT", "USDC", "DAI", "FDUSD", "USDE", "USD1", "TUSD", "USDD",
        "PYUSD", "FRAX", "LUSD", "USDP", "GUSD", "EURC", "EURT", "RLUSD",
    }
    non_crypto_symbols = {"USDG", "U", "EUSX", "USDSUI", "FIDD", "EURCV", "PAXG", "XAUT", "KAU", "DGX"}
    tokenized_markers = (
        "tokenized", "tokenised", "bstock", "bstocks", "xstock",
        "etf token", "wrapped stock", "stock token", "gold-backed",
        "gold backed", "tokenized gold", "tokenised commodity",
        "commodity-backed", "commodity backed",
    )
    # Keep the standalone GMGN layer on the same top-300 universe as the
    # main scanner. This prevents cold-start noise (unranked/long-tail tokens)
    # from appearing as first-class Fil candidates before futures validation.
    top300_symbols = {
        symbol for symbol, meta in cmc.items()
        if meta.get("cmc_rank") is not None and int(meta.get("cmc_rank")) <= 300
    }
    signals = [
        x for x in signals
        if str(x.get("symbol") or "").upper() in top300_symbols
        and str(x.get("symbol") or "").upper() not in stable_symbols
        and str(x.get("symbol") or "").upper() not in non_crypto_symbols
        and not any(
            marker in str((cmc.get(str(x.get("symbol") or "").upper()) or {}).get("name") or "").lower()
            for marker in tokenized_markers
        )
    ]

    tracked_signals = []
    for x in signals:
        overlaps = cross_asset_wallets(history, x["address"], x["chain"])
        x["overlap"] = len(overlaps)
        x["overlap_wallets"] = overlaps[:5]

        c = cmc.get(x["symbol"].upper())
        if c:
            q = c.get("quote", {}).get("USD", {})
            x["rank"] = c.get("cmc_rank")
            x["change24"] = float(q.get("percent_change_24h") or 0)
            x["change7"] = float(q.get("percent_change_7d") or 0)

        # Follow the wallets, not the coin: score only current buyers whose
        # earlier buys subsequently reached 2x+. Current entry must still be
        # early (GMGN entry-to-now <= 15% and CMC 24h <= 8%).
        proven_wallets = []
        activity_profiles = []
        wallet_kline_cache = {}
        for wallet in x.get("wallets") or []:
            activity = portfolio_activity(x["chain"], wallet, limit=200)
            profile = analyze_wallet_activity(
                x["chain"], wallet, activity, wallet_kline_cache,
                int(datetime.now(timezone.utc).timestamp()),
                # Case-normalized: stored keys mix checksummed and lowercase EVM
                # addresses, so a case-sensitive lookup silently missed a third
                # of the qualified buy rows.
                stored_rows=whv.rows_for_wallet(history, wallet),
            )
            activity_profiles.append(profile)
            if profile.get("proven"):
                proven_wallets.append(profile)

        x["proven_wallets"] = proven_wallets
        x["proven_wallet_count"] = len(proven_wallets)
        x["wallet_track_signal"] = bool(proven_wallets)
        x["historical_activity_count"] = sum(int(p.get("observed_opportunities", 0) or 0) for p in activity_profiles)
        x["historical_unknown_count"] = sum(int(p.get("unknown_opportunities", 0) or 0) for p in activity_profiles)
        x["historical_data_available"] = bool(
            x["historical_activity_count"] or x["historical_unknown_count"]
        )
        x["activity_profiles"] = activity_profiles

        # Separate shared-wallet historical evidence from current buying.
        # A shared wallet is not treated as a current buyer unless GMGN lists
        # it in the current wallet set for this asset.
        shared_profiles = []
        shared_kline_cache = {}
        for wallet in x.get("overlap_wallets") or []:
            activity = portfolio_activity(x["chain"], wallet, limit=200)
            profile = analyze_wallet_activity(
                x["chain"], wallet, activity, shared_kline_cache,
                int(datetime.now(timezone.utc).timestamp()),
                stored_rows=whv.rows_for_wallet(history, wallet),
            )
            if profile.get("opportunities", 0) or profile.get("unknown_opportunities", 0):
                shared_profiles.append(profile)
        shared_profiles.sort(
            key=lambda p: (
                bool(p.get("proven")),
                int(p.get("successful_pre_pump_entries", 0)),
                int(p.get("observed_opportunities", 0)),
                int(p.get("opportunities", 0)),
            ),
            reverse=True,
        )

        x["shared_wallet_profiles"] = shared_profiles[:8]
        x["shared_proven_wallet_count"] = sum(
            1 for p in shared_profiles if p.get("proven")
        )

        if x.get("change24", 0) <= 8 and x["buy_count"]:
            x["score"] += 5
            x["reasons"].append("price still early")
        if x.get("change24", 0) > 15:
            x["reasons"].append("already +15% 24h")

        if x["overlap"] >= 2:
            x["score"] += min(12, x["overlap"] * 3)
            x["reasons"].append(f"historical wallet overlap {x['overlap']}")

        if x["proven_wallet_count"] >= 2:
            x["score"] += min(20, 10 + 5 * x["proven_wallet_count"])
            x["reasons"].append(f"proven pre-pump wallets {x['proven_wallet_count']}")
        elif x["proven_wallet_count"] == 1:
            x["score"] += 10
            x["reasons"].append("proven pre-pump wallet")
        elif x.get("buy_count"):
            x["reasons"].append("smart-money buy, historical proof not yet established")

        # This is the actual Fil wallet-tracking gate. A coin is surfaced by
        # the wallet-copy layer only when a currently buying wallet has a
        # documented prior 2x+ entry and the current entry is still early.
        if x["wallet_track_signal"] and x.get("change24", 0) <= 8:
            tracked_signals.append(x)

    save_history(history)

    # Persistent GMGN history counters. These are intentionally based on the
    # stored wallet keys/records, not only the current 30-minute feed, so the
    # Telegram report shows the true historical coverage of the bot.
    history_unique_wallets = len(history)
    history_total_records = sum(len(rows) for rows in history.values())
    history_wallets_with_buys = sum(
        1 for rows in history.values()
        if any(str(r.get("side") or "").lower() == "buy" for r in rows)
    )

    # Count unique currently-proven wallets separately from candidate count.
    current_proven_wallets = {
        str(wallet.get("wallet") or "")
        for candidate in signals
        for wallet in (candidate.get("proven_wallets") or [])
        if wallet.get("wallet")
    }

    # The wallet-track layer is primary. Fall back to the broader Smart Money
    # feed only when no proven-wallet early entries are available, so the bot
    # never goes silent during a cold-start history period.
    if tracked_signals:
        signals = tracked_signals
    else:
        signals = [x for x in signals if x.get("buy_count")]
        for x in signals:
            x["reasons"].append("cold-start / no proven wallet history yet")

    signals.sort(
        key=lambda x: (
            x.get("wallet_track_signal", False),
            x.get("proven_wallet_count", 0),
            x.get("score", 0),
            x.get("buy_usd", 0),
            x.get("buy_count", 0),
        ),
        reverse=True,
    )

    # Historical validation of every stored wallet, run offline so the proven
    # classification reflects evidence the project owns rather than live API
    # reachability. UNKNOWN is reported as UNKNOWN, never as a 0% performance.
    stored_validation = whv.validate_history(history)

    lines = [
        "🐋 FIL BEFORE PUMP — GMGN SMART MONEY LAYER",
        "",
        "Priority: Smart Money / whale activity before technical confirmation.",
        "Source: GMGN Smart Money feed (read-only).",
        "No trade execution is enabled.",
        "",
        f"📚 GMGN History: {history_unique_wallets:,} unique wallets | "
        f"{history_total_records:,} stored records | {history_wallets_with_buys:,} wallets with buys",
        # These two lines count different populations and must not be read as the
        # same number. This line counts only PROVEN wallets that are *also*
        # current buyers in this run's live GMGN feed, so it is legitimately 0
        # when no proven wallet happens to be buying right now. The next line is
        # the total PROVEN count across all stored history.
        # When live data was unavailable (rate limit / budget exhausted) the
        # live-feed number is deliberately NOT shown as a 0: it is reported as
        # unavailable, because a missing live answer is not the same as "none".
        (
            f"🏆 Proven wallets buying NOW in the live GMGN feed: "
            f"{len(current_proven_wallets):,} "
            f"(current-feed subset, not the total historical count)"
            if not (is_provider_rate_limited() or activity_budget_exhausted())
            else f"🏆 Proven wallets buying NOW in the live GMGN feed: "
                 f"DATA UNAVAILABLE — live GMGN feed state (see banner)"
        ),
        f"🗂 TOTAL historically PROVEN wallets (all stored history): "
        f"{stored_validation['proven_wallets']:,} | "
        f"{stored_validation['classification_counts'].get(whv.ACTIVITY_BUT_UNPROVEN, 0):,} "
        f"historical-but-unproven | "
        f"{stored_validation['classification_counts'].get(whv.NO_HISTORY, 0):,} cold-start",
        f"🔬 Reconstructed entries: {stored_validation['reconstructed_entries']:,} | "
        f"with peak/MFE: {stored_validation['entries_with_valid_peak']:,} | "
        f"with exit: {stored_validation['entries_with_valid_exit']:,} | "
        f"still holding: {stored_validation['entries_holding_no_exit']:,} | "
        f"unknown windows: {stored_validation['unknown_windows']:,}",
        f"📏 PROVEN rule: >={whv.MIN_OBSERVED_ENTRIES} observed entries, "
        f">={whv.MIN_SUCCESSFUL_ENTRIES} genuine {whv.TARGET_MULTIPLE:g}x pre-pump hits, "
        f"win rate >={whv.MIN_WIN_RATE_PCT:g}% (chain+contract identity)",
        "",
    ]

    # Provider availability is reported as an explicit condition, never folded
    # into a zero. A rate limit or an exhausted activity budget means some
    # live-feed counts below are UNKNOWN for this run, so the banner guards
    # every number that depends on live GMGN data.
    if is_provider_rate_limited() or activity_budget_exhausted():
        warnings = []
        if is_provider_rate_limited():
            warnings.append(
                "DATA UNAVAILABLE / RATE LIMITED: GMGN returned HTTP 429 "
                "(rate limit or temporary ban) during this run. Live wallet-activity "
                "counts below are NOT available; do not read them as zero."
            )
        if activity_budget_exhausted():
            warnings.append(
                "ACTIVITY BUDGET EXHAUSTED: this run's capped portfolio-activity "
                "calls were used up, so wallets beyond the cap were not queried. "
                "Any missing live counts are UNKNOWN, not zero."
            )
        for w in warnings:
            lines.append(f"⚠️ {w}")
        lines.append("")

    for x in signals[:25]:
        rank = f" #{x['rank']}" if x.get("rank") else ""
        move = f" | 24h {x['change24']:+.1f}% | 7d {x['change7']:+.1f}%" if x.get("change24") is not None else ""
        wallets = ", ".join(w[:8] + "…" for w in x["wallets"][:4])
        proven_text = []
        for w in x.get("activity_profiles", [])[:4]:
            # Report the three states distinctly. A wallet with no reconstructed
            # evidence is COLD_START, a wallet with entries but no usable
            # forward window is UNKNOWN, and neither is a losing wallet.
            if not int(w.get("opportunities", 0) or 0):
                status = "سابقه کافی نیست (cold-start: هیچ خرید قابل ارزیابی ثبت نشده)"
            elif int(w.get("observed_opportunities", 0) or 0) == 0:
                status = (
                    f"سابقه ثبت شد ولی پنجره قیمتی قابل مشاهده نیست (نامشخص، نه ضرر)"
                    f" | {w.get('unknown_opportunities', 0)} فرصت"
                )
            elif w.get("pre_pump_win_rate") is not None:
                status = f"موفق {w['successful_pre_pump_entries']}/{w['observed_opportunities']} ({w['pre_pump_win_rate']:.0f}%)"
            else:
                status = f"بررسی‌شده {w['observed_opportunities']} | نامشخص {w['unknown_opportunities']}"
            if w.get("history_class") == whv.PROVEN:
                status = "✅ اثبات‌شده | " + status
            elif w.get("history_class") == whv.ACTIVITY_BUT_UNPROVEN:
                status = "🟡 سابقه دارد ولی اثبات کافی نیست | " + status
            examples = ", ".join(
                f"{e['symbol']} {e['peak_multiple']:.1f}x"
                for e in w.get("recent_examples", [])[:3]
                if e.get("peak_multiple") is not None
            )
            proven_text.append(
                f"{w['wallet'][:8]}… | {status}"
                + (f" | ارزهای قبلی: {examples}" if examples else "")
            )
        track = "🎯 ردپای ولت معتبر" if x.get("wallet_track_signal") else "🧠 Smart Money"
        shared_history = []
        for p in x.get("shared_wallet_profiles", [])[:3]:
            examples = ", ".join(
                f"{e['symbol']} {e['multiple']:.1f}x"
                + (f"/{e['move_days']:.1f}d" if e.get("move_days") is not None else "")
                for e in p.get("recent_examples", [])[:2]
            )
            # Read every counter from the keys the live and offline profiles
            # actually publish. ``dict.get(k, fallback)`` evaluates its fallback
            # eagerly, so the previous ``p['successful_prior_buys']`` /
            # ``p['prior_buys']`` / ``p['weighted_win_rate']`` defaults raised
            # KeyError on both paths and killed the whole report.
            successes_shown = int(p.get("successful_pre_pump_entries") or 0)
            attempts_shown = int(p.get("observed_opportunities") or p.get("opportunities") or 0)
            # UNKNOWN (no observable forward window) stays UNKNOWN. It is
            # reported as a label and never formatted as a percentage, so an
            # unobservable wallet can never be shown as 0% performance.
            win_rate = p.get("pre_pump_win_rate")
            win_rate_text = "نامشخص" if win_rate is None else f"{win_rate:.0f}%"
            shared_history.append(
                f"{p['wallet'][:8]}… {successes_shown}/{attempts_shown}"
                f" ({win_rate_text})"
                + (f" | {examples}" if examples else "")
            )
        shared_text = (
            f"🔗 سابقه ولت‌های مشترک ({x.get('shared_proven_wallet_count', 0)} موفق): "
            + " | ".join(shared_history)
            if shared_history else
            "🔗 سابقه ولت‌های مشترک: داده تاریخی کافی نیست"
        )
        lines.append(
            f"🔹 {x['symbol']} [{x['chain']}] {rank}\n"
            f"{track} | Score {x['score']} | SM buys {x['buy_count']} | wallets {len(x['wallets'])} | "
            f"buy volume {x['buy_usd']:,.0f}{move}\n"
            + (
                f"💡 ورود قبلیِ قابل‌اثبات: {x.get('proven_wallet_count', 0)} | "
                f"بررسی تاریخی: {x.get('historical_activity_count', 0)} | "
                f"نامشخص: {x.get('historical_unknown_count', 0)}\n"
                if x.get("historical_data_available")
                else "💡 سابقه تاریخی ولت: ⚪ داده کافی برای ارزیابی این ولت‌ها وجود ندارد\n"
            )
            + (f"👛 {chr(10).join(proven_text)}\n" if proven_text else "")
            + f"Reasons: {', '.join(x['reasons'][:8])}\n"
            + f"Wallets: {wallets}\n"
            + shared_text
        )

    send_telegram("\n\n".join(lines))
    print("\n".join(lines))


if __name__ == "__main__":
    main()
