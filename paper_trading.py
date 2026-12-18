"""Account-level paper trading for Fil Before Pump.

Exchange-free simulator. New positions are sized from account risk, margin and
round-trip fees. Legacy records are retained verbatim and are not assigned
invented quantities or PnL.
"""
from __future__ import annotations

import fcntl
import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from risk_engine import evaluate
from execution_safety import paper_trading_enabled, emergency_stop_active

STATE_FILE = Path("paper_trades.json")
SCHEMA_VERSION = 2
INITIAL_EQUITY_USD = 100.0
RISK_PER_TRADE_PCT = 1.0
MAX_LEVERAGE = 4.0
DAILY_LOSS_LIMIT_USD = 3.0
MAX_OPEN = 10
TAKER_FEE_RATE = 0.0005
# Conservative provisional market-order slippage: 5 bps on entry and exit.
SLIPPAGE_RATE = 0.0005
MAX_PRICE_AGE_SECONDS = 120
ALLOWED_FUTURES_SOURCES = {"Binance Futures", "Bybit Futures", "Gate Futures"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _num(v: Any, default: float = 0.0) -> float:
    try:
        value = float(v)
        return value if math.isfinite(value) else default
    except (TypeError, ValueError):
        return default


def _new_account() -> dict[str, Any]:
    return {
        "initial_equity_usd": INITIAL_EQUITY_USD,
        "realized_pnl_usd": 0.0,
        "daily_date_utc": _today(),
        "daily_start_equity_usd": INITIAL_EQUITY_USD,
        "daily_loss_limit_usd": DAILY_LOSS_LIMIT_USD,
        "risk_per_trade_pct": RISK_PER_TRADE_PCT,
        "max_leverage": MAX_LEVERAGE,
        "taker_fee_rate": TAKER_FEE_RATE,
    }



def _fresh_price_map(current_prices: dict[str, Any] | None) -> dict[str, float]:
    """Accept only timestamped, recent futures quotes from supported venues."""
    if not isinstance(current_prices, dict):
        return {}
    now = datetime.now(timezone.utc)
    fresh: dict[str, float] = {}
    for symbol, quote in current_prices.items():
        if not isinstance(quote, dict):
            continue
        source = str(quote.get("source") or "")
        if source not in ALLOWED_FUTURES_SOURCES:
            continue
        try:
            observed = datetime.fromisoformat(str(quote.get("observed_at") or "").replace("Z", "+00:00"))
            if observed.tzinfo is None:
                continue
            age = (now - observed.astimezone(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            continue
        price = _num(quote.get("price"), -1.0)
        if age < -5 or age > MAX_PRICE_AGE_SECONDS or price <= 0:
            continue
        fresh[str(symbol).upper()] = price
    return fresh

def _load() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return {
            "schema_version": SCHEMA_VERSION,
            "mode": "PAPER_ONLY",
            "orders_enabled": False,
            "open": [],
            "closed": [],
            "account": _new_account(),
        }
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"refusing to overwrite unreadable paper-trading state: {STATE_FILE}"
        ) from exc
    if not isinstance(data, dict):
        raise RuntimeError("refusing to overwrite paper-trading state with a non-object root")
    if data.get("mode", "PAPER_ONLY") != "PAPER_ONLY" or data.get("orders_enabled") is True:
        raise RuntimeError("refusing to load a non-paper or execution-enabled trading state")
    if not isinstance(data.get("open", []), list) or not isinstance(data.get("closed", []), list):
        raise RuntimeError("refusing to overwrite paper-trading state with invalid open/closed collections")
    equity_history = data.get("equity_history", [])
    if not isinstance(equity_history, list):
        raise RuntimeError("refusing to overwrite paper-trading state with invalid equity history")
    for point in equity_history:
        if not isinstance(point, dict) or not math.isfinite(_num(point.get("equity_usd"), float("nan"))):
            raise RuntimeError("refusing to overwrite paper-trading state with invalid equity history point")
    if "equity_history_baseline_peak_usd" in data:
        baseline_peak = _num(data.get("equity_history_baseline_peak_usd"), float("nan"))
        if not math.isfinite(baseline_peak) or baseline_peak <= 0:
            raise RuntimeError("refusing to overwrite paper-trading state with invalid equity history baseline")
    if any(not isinstance(x, dict) for x in data.get("open", []) + data.get("closed", [])):
        raise RuntimeError("refusing to overwrite paper-trading state with invalid trade records")

    data.setdefault("mode", "PAPER_ONLY")
    data["orders_enabled"] = False
    data.setdefault("open", [])
    data.setdefault("closed", [])
    data.setdefault("schema_version", SCHEMA_VERSION)
    # Only a genuinely absent account field is a legacy schema migration.
    # An explicitly persisted null is corrupt state and must fail closed.
    if "account" not in data:
        account = _new_account()
        data["account"] = account
    else:
        account = data["account"]
    if not isinstance(account, dict):
        raise RuntimeError("refusing to overwrite paper-trading state with invalid account data")
    defaults = _new_account()
    for key, value in defaults.items():
        account.setdefault(key, value)
    # Persisted account values are authoritative risk inputs. Never coerce
    # malformed values (especially realized PnL) to defaults: doing so can
    # erase losses and permit entries against overstated equity.
    numeric_bounds = {
        "initial_equity_usd": (0.0, float("inf"), False),
        "realized_pnl_usd": (-float("inf"), float("inf"), True),
        "daily_start_equity_usd": (0.0, float("inf"), False),
        "daily_loss_limit_usd": (0.0, float("inf"), False),
        "risk_per_trade_pct": (0.0, 100.0, False),
        "max_leverage": (0.0, 100.0, False),
        "taker_fee_rate": (0.0, 0.01, False),
    }
    for field, (minimum, maximum, allow_minimum) in numeric_bounds.items():
        value = account.get(field)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise RuntimeError(f"invalid persisted paper account {field}")
        if (value < minimum if allow_minimum else value <= minimum) or value > maximum:
            raise RuntimeError(f"invalid persisted paper account {field}")
    try:
        datetime.fromisoformat(str(account.get("daily_date_utc")))
    except (TypeError, ValueError):
        raise RuntimeError("invalid persisted paper account daily_date_utc")
    data["schema_version"] = SCHEMA_VERSION
    return data


def _save(state: dict[str, Any]) -> None:
    # Never trim the closed ledger: every prior trade is retained.
    temporary = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
    payload = json.dumps(state, ensure_ascii=False, indent=2, allow_nan=False)
    with temporary.open("w", encoding="utf-8") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(STATE_FILE)


def _is_accounted(position: dict[str, Any]) -> bool:
    return position.get("accounting_version") == 1 and _num(position.get("quantity")) > 0


def _reserved_open_stop_risk(open_positions: list[dict[str, Any]]) -> float:
    """Worst-case modeled loss to each accounted position's stop, including costs."""
    return sum(
        max(0.0, _num(position.get("actual_stop_risk_usd"), float("nan")))
        for position in open_positions if _is_accounted(position)
    )


def _has_unquantified_open_risk(open_positions: list[dict[str, Any]]) -> bool:
    for position in open_positions:
        if not _is_accounted(position):
            return True
        risk = _num(position.get("actual_stop_risk_usd"), float("nan"))
        if not math.isfinite(risk) or risk <= 0:
            return True
    return False


def _used_margin(open_positions: list[dict[str, Any]]) -> float:
    return sum(
        _num(p.get("initial_margin_usd"))
        for p in open_positions if _is_accounted(p)
    )


def _account_snapshot(state: dict[str, Any]) -> dict[str, float]:
    account = state["account"]
    realized = _num(account.get("realized_pnl_usd"))
    unrealized_gross = 0.0
    estimated_exit_fees = 0.0
    for position in state["open"]:
        if not _is_accounted(position):
            continue
        mark = _num(position.get("last_price"), _num(position.get("entry_price")))
        qty = _num(position.get("quantity"))
        if mark <= 0 or qty <= 0:
            continue
        exit_fill = mark * (1.0 - SLIPPAGE_RATE)
        unrealized_gross += qty * (exit_fill - _num(position.get("entry_price")))
        estimated_exit_fees += qty * exit_fill * _num(account.get("taker_fee_rate"), TAKER_FEE_RATE)
    unrealized_net = unrealized_gross - estimated_exit_fees
    equity = _num(account.get("initial_equity_usd")) + realized + unrealized_net
    margin = _used_margin(state["open"])
    return {
        "realized_pnl_usd": round(realized, 8),
        "unrealized_gross_pnl_usd": round(unrealized_gross, 8),
        "estimated_exit_fees_usd": round(estimated_exit_fees, 8),
        "unrealized_net_pnl_usd": round(unrealized_net, 8),
        "equity_usd": round(equity, 8),
        "used_margin_usd": round(margin, 8),
        "available_margin_usd": round(max(0.0, equity - margin), 8),
    }


def calculate_performance_metrics(state: dict[str, Any]) -> dict[str, Any]:
    """Read-only realized performance metrics; legacy/unaccounted rows are excluded."""
    if not isinstance(state, dict):
        state = {}
    closed = state.get("closed") if isinstance(state.get("closed"), list) else []
    accounted = [
        row for row in closed
        if isinstance(row, dict) and row.get("accounting_status") == "ACCOUNTED"
        and math.isfinite(_num(row.get("net_pnl_usd"), float("nan")))
    ]
    pnls = [_num(row.get("net_pnl_usd")) for row in accounted]
    gains = sum(value for value in pnls if value > 0)
    losses = sum(value for value in pnls if value < 0)
    equity = _num((state.get("account") or {}).get("initial_equity_usd"), INITIAL_EQUITY_USD)
    # Retain the realized closed-trade drawdown as historical evidence.
    realized_equity = equity
    realized_peak = equity
    realized_max_drawdown = 0.0
    for value in pnls:
        realized_equity += value
        realized_peak = max(realized_peak, realized_equity)
        if realized_peak > 0:
            realized_max_drawdown = max(
                realized_max_drawdown,
                (realized_peak - realized_equity) / realized_peak * 100.0,
            )

    max_drawdown = realized_max_drawdown
    equity_history = state.get("equity_history")
    if isinstance(equity_history, list) and equity_history:
        # The baseline is the realized-equity high-water mark before the first
        # mark-to-market sample. Subsequent samples preserve open-position peaks
        # and troughs across updates, not just the latest quote.
        peak = max(
            equity,
            _num(state.get("equity_history_baseline_peak_usd"), equity),
        )
        for point in equity_history:
            point_equity = _num(point.get("equity_usd"), float("nan")) if isinstance(point, dict) else float("nan")
            if not math.isfinite(point_equity):
                continue
            if peak > 0:
                max_drawdown = max(max_drawdown, (peak - point_equity) / peak * 100.0)
            peak = max(peak, point_equity)
    else:
        peak = realized_peak

    # Also include the latest mark-to-market point for older states without a
    # recorded equity curve and to reflect the newest quote in every report.
    open_positions = state.get("open") if isinstance(state.get("open"), list) else []
    account = state.get("account") if isinstance(state.get("account"), dict) else {}
    mark_to_market_equity = None
    unrealized_net = 0.0
    mark_to_market_complete = state.get("_mark_to_market_complete", True)
    if account and mark_to_market_complete:
        snapshot = _account_snapshot({"account": account, "open": open_positions})
        mark_to_market_equity = snapshot["equity_usd"]
        unrealized_net = snapshot["unrealized_net_pnl_usd"]
        if peak > 0:
            max_drawdown = max(
                max_drawdown,
                (peak - mark_to_market_equity) / peak * 100.0,
            )
        peak = max(peak, mark_to_market_equity)

    count = len(pnls)
    return {
        "net_profit_usd": round(sum(pnls), 8),
        "gross_profit_usd": round(gains, 8),
        "gross_loss_usd": round(losses, 8),
        "profit_factor": round(gains / abs(losses), 6) if losses < 0 else (None if gains == 0 else None),
        # A stale historical curve is not a current drawdown measurement.
        # Preserve it separately for historical analysis while withholding the
        # current max_drawdown_pct whenever any open-position mark is incomplete.
        "max_drawdown_pct": round(max(0.0, max_drawdown), 6) if mark_to_market_complete else None,
        "historical_max_drawdown_pct": round(max(0.0, max_drawdown), 6),
        "mark_to_market_equity_usd": round(mark_to_market_equity, 8) if mark_to_market_equity is not None else None,
        "open_unrealized_net_pnl_usd": round(unrealized_net, 8) if mark_to_market_equity is not None else None,
        "open_position_count": len(open_positions),
        "closed_trade_count": count,
        "legacy_unaccounted_closed_count": len(closed) - count,
        "win_count": sum(value > 0 for value in pnls),
        "loss_count": sum(value < 0 for value in pnls),
        "win_rate_pct": round(sum(value > 0 for value in pnls) / count * 100.0, 4) if count else 0.0,
        "expectancy_usd": round(sum(pnls) / count, 8) if count else 0.0,
        "slippage_cost_usd": round(sum(_num(row.get("total_slippage_usd")) for row in accounted), 8),
    }


def _close(
    position: dict[str, Any],
    market_exit_price: float,
    reason: str,
    at: str,
    account: dict[str, Any],
) -> None:
    entry = _num(position.get("entry_price"))
    if entry <= 0:
        return
    exit_price = market_exit_price * (1.0 - SLIPPAGE_RATE)
    exit_slippage = max(0.0, market_exit_price - exit_price)
    pnl_pct = ((exit_price - entry) / entry) * 100.0
    details: dict[str, Any] = {
        "status": "CLOSED",
        "exit_market_price": round(market_exit_price, 12),
        "exit_price": round(exit_price, 12),
        "exit_slippage_rate": SLIPPAGE_RATE,
        "exit_reason": reason,
        "exit_time": at,
        "pnl_pct": round(pnl_pct, 4),
    }
    if _is_accounted(position):
        qty = _num(position.get("quantity"))
        gross = qty * (exit_price - entry)
        exit_fee = qty * exit_price * _num(account.get("taker_fee_rate"), TAKER_FEE_RATE)
        entry_fee = _num(position.get("entry_fee_usd"))
        net = gross - entry_fee - exit_fee
        # Entry fee was debited when the position opened; book gross PnL and exit fee now.
        account["realized_pnl_usd"] = round(
            _num(account.get("realized_pnl_usd")) + gross - exit_fee, 8
        )
        details.update({
            "gross_pnl_usd": round(gross, 8),
            "entry_fee_usd": round(entry_fee, 8),
            "exit_fee_usd": round(exit_fee, 8),
            "entry_slippage_usd": round(_num(position.get("entry_slippage_usd")), 8),
            "exit_slippage_usd": round(qty * exit_slippage, 8),
            "total_slippage_usd": round(_num(position.get("entry_slippage_usd")) + qty * exit_slippage, 8),
            "net_pnl_usd": round(net, 8),
            "net_pnl_pct": round(net / (entry * qty) * 100.0, 6) if entry * qty > 0 else 0.0,
            "pnl_multiple_of_risk": (
                round(net / _num(position.get("actual_stop_risk_usd")), 4)
                if _num(position.get("actual_stop_risk_usd")) > 0 else None
            ),
            "accounting_status": "ACCOUNTED",
        })
    else:
        # Legacy positions have no reliable quantity or fee history.
        details["accounting_status"] = "LEGACY_UNSIZED"
    position.update(details)


def open_positions_for_monitoring() -> list[dict[str, Any]]:
    """Read open positions without mutating the paper ledger."""
    lock_path = STATE_FILE.with_name(STATE_FILE.name + ".lock")
    with lock_path.open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_SH)
        try:
            return [dict(row) for row in _load().get("open", [])]
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def update(
    plans: list[dict[str, Any]],
    current_prices: dict[str, Any] | None = None,
    *,
    stop_candles: dict[str, Any] | None = None,
    enabled: bool = False,
) -> dict[str, Any]:
    """Serialize paper-state updates; mutation requires explicit opt-in."""
    if not enabled or not paper_trading_enabled():
        reason = "emergency_stop_active" if emergency_stop_active() else "explicit_opt_in_required"
        return {"mode": "PAPER_ONLY", "disabled": True, "reason": reason, "orders_enabled": False, "summary": {"orders_enabled": False}}
    prices = _fresh_price_map(current_prices)
    if not prices:
        return {"mode": "PAPER_ONLY", "disabled": True, "reason": "no_fresh_futures_prices", "orders_enabled": False, "summary": {"orders_enabled": False}}
    lock_path = STATE_FILE.with_name(STATE_FILE.name + ".lock")
    with lock_path.open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            price_sources = {
                str(symbol).upper(): str(quote.get("source") or "")
                for symbol, quote in (current_prices or {}).items()
                if isinstance(quote, dict)
            }
            return _update_locked(plans, prices, stop_candles or {}, price_sources)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _update_locked(
    plans: list[dict[str, Any]],
    current_prices: dict[str, float] | None = None,
    stop_candles: dict[str, Any] | None = None,
    price_sources: dict[str, str] | None = None,
) -> dict[str, Any]:
    state = _load()
    account = state["account"]
    prices = {str(k).upper(): _num(v) for k, v in (current_prices or {}).items()}
    now = _now()
    by_symbol = {
        str(p.get("symbol") or "").upper(): p
        for p in plans if str(p.get("symbol") or "")
    }

    still_open = []
    closed_symbols = set()
    stale_open_position = False
    legacy_close_requires_reconciliation = False
    stop_candles = stop_candles if isinstance(stop_candles, dict) else {}
    price_sources = price_sources if isinstance(price_sources, dict) else {}

    # Establish a new UTC-day baseline before this update can realize any
    # post-midnight stop/target exits. Require a fresh, same-venue quote for
    # every open position; otherwise defer rollover and block entries below.
    today = _today()
    if account.get("daily_date_utc") != today:
        all_marks_fresh = all(
            prices.get(str(pos.get("symbol") or "").upper(), 0.0) > 0
            and bool(pos.get("source"))
            and price_sources.get(str(pos.get("symbol") or "").upper()) == str(pos.get("source") or "")
            for pos in state["open"]
        )
        if all_marks_fresh:
            for pos in state["open"]:
                pos["last_price"] = prices[str(pos.get("symbol") or "").upper()]
            baseline_snapshot = _account_snapshot(state)
            account["daily_date_utc"] = today
            account["daily_start_equity_usd"] = baseline_snapshot["equity_usd"]

    for pos in state["open"]:
        symbol = str(pos.get("symbol") or "").upper()
        current = prices.get(symbol, 0.0)
        source = str(pos.get("source") or "")
        candles = stop_candles.get(symbol)
        candle_error = False
        normalized = []
        if current <= 0 or not source or price_sources.get(symbol) != source or not isinstance(candles, list):
            candle_error = True
        else:
            for row in candles:
                if not isinstance(row, (list, tuple)) or len(row) < 5:
                    candle_error = True
                    break
                try:
                    ts = int(row[0])
                    op, high, low, close = (_num(row[i], float("nan")) for i in range(1, 5))
                except (TypeError, ValueError, OverflowError):
                    candle_error = True
                    break
                if ts <= 0 or not all(math.isfinite(v) and v > 0 for v in (op, high, low, close)) or low > high:
                    candle_error = True
                    break
                normalized.append((ts, op, high, low, close))
            normalized.sort(key=lambda item: item[0])
        entry = _num(pos.get("entry_price"))
        sl = _num(pos.get("stop_price"))
        tp1 = _num(pos.get("take_profit_1_price"))
        tp2 = _num(pos.get("take_profit_2_price"))
        entry_time = pos.get("entry_time")
        try:
            entry_ms = int(datetime.fromisoformat(str(entry_time).replace("Z", "+00:00")).timestamp() * 1000)
        except (TypeError, ValueError, OverflowError):
            entry_ms = 0
            candle_error = True
        # A candle is processed only after it has closed. Start at the first
        # full minute after entry to avoid attributing pre-entry lows/highs.
        last_checked = _num(pos.get("last_stop_check_candle_ts"), 0)
        expected = int(last_checked) + 60000 if last_checked else ((entry_ms // 60000) + 1) * 60000
        completed = [item for item in normalized if item[0] >= expected and item[0] + 60000 <= int(datetime.now(timezone.utc).timestamp() * 1000)]
        if not completed or candle_error or completed[0][0] != expected:
            stale_open_position = True
            pos["stop_monitoring_complete"] = False
            pos["last_seen_at"] = now
            still_open.append(pos)
            continue

        # Process the longest contiguous prefix from the saved cursor. A
        # bounded API page may not reach the live tail after a long outage;
        # advancing only through this verified prefix allows the next poll to
        # fetch the next page while all entries remain blocked.
        contiguous = [completed[0]]
        for item in completed[1:]:
            if item[0] - contiguous[-1][0] != 60000:
                break
            contiguous.append(item)
        latest_expected = (int(datetime.now(timezone.utc).timestamp() * 1000) // 60000 - 1) * 60000
        coverage_complete = contiguous[-1][0] == latest_expected
        if not coverage_complete:
            stale_open_position = True

        reason = None
        fill_market = current
        for ts, op, high, low, close in contiguous:
            if entry > 0:
                pos["mfe_pct"] = max(_num(pos.get("mfe_pct")), ((high - entry) / entry) * 100.0)
                pos["mae_pct"] = min(_num(pos.get("mae_pct")), ((low - entry) / entry) * 100.0)
            stop_hit = sl > 0 and low <= sl
            target_hit = tp2 > 0 and high >= tp2
            if stop_hit:
                # OHLC cannot reveal event order. Stop wins ties; gap-through
                # fills at the candle open, otherwise at the stop trigger.
                reason = "STOP_LOSS"
                fill_market = min(op, sl) if op <= sl else sl
                break
            if target_hit:
                reason = "TAKE_PROFIT_2"
                fill_market = max(op, tp2) if op >= tp2 else tp2
                break
            if tp1 > 0 and high >= tp1 and not pos.get("tp1_touched"):
                pos["tp1_touched"] = True
                pos["tp1_touched_at"] = datetime.fromtimestamp(ts / 1000, timezone.utc).isoformat()
        pos["last_stop_check_candle_ts"] = contiguous[-1][0]
        pos["stop_monitoring_complete"] = coverage_complete
        pos["last_price"] = current
        pos["last_seen_at"] = now
        if reason:
            if not _is_accounted(pos):
                legacy_close_requires_reconciliation = True
            _close(pos, fill_market, reason, now, account)
            state["closed"].append(pos)
            closed_symbols.add(symbol)
        else:
            still_open.append(pos)
    state["open"] = still_open
    # Once an unquantified legacy position closes, its realized impact cannot
    # be reconstructed safely. Keep new entries blocked until explicit ledger
    # reconciliation; never silently release the unknown-risk reservation.
    state["legacy_reconciliation_required"] = (
        bool(state.get("legacy_reconciliation_required"))
        or legacy_close_requires_reconciliation
    )

    # If quotes were incomplete at rollover, retain the previous date and
    # baseline. A later update with complete fresh marks will establish it
    # before any exits from that update are booked.
    snapshot = _account_snapshot(state)
    daily_pnl = snapshot["equity_usd"] - _num(account.get("daily_start_equity_usd"))
    daily_limit = abs(_num(account.get("daily_loss_limit_usd"), DAILY_LOSS_LIMIT_USD))
    reserved_open_risk = _reserved_open_stop_risk(state["open"])
    unknown_open_risk = _has_unquantified_open_risk(state["open"])
    daily_risk_used = max(0.0, -daily_pnl) + reserved_open_risk
    reconciliation_blocked = bool(state.get("legacy_reconciliation_required"))
    daily_blocked = (
        daily_pnl <= -daily_limit or unknown_open_risk
        or daily_risk_used >= daily_limit or stale_open_position
        or reconciliation_blocked
    )

    open_symbols = {str(p.get("symbol") or "").upper() for p in state["open"]}
    # Never size a new position against equity containing a stale open-position mark.
    for plan in ([] if stale_open_position else plans):
        if str(plan.get("state")) != "PAPER_READY":
            continue
        if not evaluate(plan)["approved"]:
            continue
        symbol = str(plan.get("symbol") or "").upper()
        market_entry = _num(prices.get(symbol), 0.0)
        if not symbol or market_entry <= 0 or symbol in open_symbols or symbol in closed_symbols:
            continue
        if daily_blocked or len(state["open"]) >= MAX_OPEN:
            break

        risk = plan.get("risk") if isinstance(plan.get("risk"), dict) else {}
        stop_pct = abs(_num(risk.get("stop_loss_pct"), 3.0))
        tp1_pct = abs(_num(risk.get("take_profit_1_pct"), 6.0))
        tp2_pct = abs(_num(risk.get("take_profit_2_pct"), 10.0))
        if not 0 < stop_pct < 100:
            continue
        leverage = min(
            MAX_LEVERAGE,
            max(1.0, _num(risk.get("leverage_cap"), MAX_LEVERAGE)),
        )
        risk_pct = min(
            RISK_PER_TRADE_PCT,
            max(0.0, _num(risk.get("max_account_risk_pct"), RISK_PER_TRADE_PCT)),
        )
        snapshot = _account_snapshot(state)
        equity = snapshot["equity_usd"]
        available_margin = snapshot["available_margin_usd"]
        if equity <= 0 or available_margin <= 0 or risk_pct <= 0:
            continue

        entry = market_entry * (1.0 + SLIPPAGE_RATE)
        entry_slippage = entry - market_entry
        stop_price = entry * (1.0 - stop_pct / 100.0)
        stop_fill = stop_price * (1.0 - SLIPPAGE_RATE)
        fee_rate = _num(account.get("taker_fee_rate"), TAKER_FEE_RATE)
        risk_budget = equity * risk_pct / 100.0
        # Per-unit stop loss includes entry/exit slippage and both taker fees.
        loss_per_unit = (entry - stop_fill) + entry * fee_rate + stop_fill * fee_rate
        if loss_per_unit <= 0:
            continue
        risk_qty = risk_budget / loss_per_unit
        margin_cap_qty = (available_margin * leverage) / entry
        quantity = min(risk_qty, margin_cap_qty)
        # Reserve the full modeled stop loss of every open position against the
        # daily cap before admitting another entry. Unknown legacy risk fails closed.
        candidate_stop_risk = quantity * loss_per_unit
        reserved_open_risk = _reserved_open_stop_risk(state["open"])
        if unknown_open_risk or max(0.0, -daily_pnl) + reserved_open_risk + candidate_stop_risk > daily_limit + 1e-9:
            continue
        notional = quantity * entry
        initial_margin = notional / leverage
        if quantity <= 0 or initial_margin > available_margin + 1e-9:
            continue

        entry_fee = notional * fee_rate
        actual_stop_risk = quantity * loss_per_unit
        position = {
            "id": f"PT-{symbol}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S%f')}",
            "symbol": symbol,
            "rank": plan.get("rank"),
            "direction": "LONG_PAPER",
            "status": "OPEN",
            "accounting_version": 1,
            "entry_price": round(entry, 12),
            "entry_market_price": round(market_entry, 12),
            "entry_slippage_rate": SLIPPAGE_RATE,
            "entry_slippage_usd": round(quantity * entry_slippage, 8),
            "entry_time": now,
            "source": str((price_sources or {}).get(symbol) or ""),
            "last_stop_check_candle_ts": 0,
            "stop_monitoring_complete": False,
            "last_price": round(market_entry, 12),
            "quantity": round(quantity, 12),
            "notional_usd": round(notional, 8),
            "leverage": leverage,
            "initial_margin_usd": round(initial_margin, 8),
            "risk_budget_usd": round(risk_budget, 8),
            "actual_stop_risk_usd": round(actual_stop_risk, 8),
            "entry_fee_usd": round(entry_fee, 8),
            "stop_price": round(stop_price, 12),
            "take_profit_1_price": round(entry * (1 + tp1_pct / 100.0), 12),
            "take_profit_2_price": round(entry * (1 + tp2_pct / 100.0), 12),
            "fee_rate": fee_rate,
            "slippage_rate": SLIPPAGE_RATE,
            "wallet_conviction_score": plan.get("wallet_conviction_score"),
            "wallet_active": plan.get("wallet_active"),
            "wallet_proven": plan.get("wallet_proven"),
            "wallet_shared": plan.get("wallet_shared"),
            "signal_wallets": plan.get("signal_wallets") or [],
            "wallet_exit_pressure": plan.get("wallet_exit_pressure"),
            "fil_confluence_score": plan.get("fil_confluence_score"),
            "mfe_pct": 0.0,
            "mae_pct": 0.0,
            "tp1_touched": False,
            "created_at": now,
        }
        state["open"].append(position)
        open_symbols.add(symbol)
        # Entry fee is immediately deducted from the account ledger.
        account["realized_pnl_usd"] = round(
            _num(account.get("realized_pnl_usd")) - entry_fee, 8
        )
        snapshot = _account_snapshot(state)
        daily_pnl = snapshot["equity_usd"] - _num(account.get("daily_start_equity_usd"))
        daily_risk_used = max(0.0, -daily_pnl) + _reserved_open_stop_risk(state["open"])
        daily_blocked = daily_pnl <= -daily_limit or _has_unquantified_open_risk(state["open"]) or daily_risk_used >= daily_limit

    snapshot = _account_snapshot(state)
    daily_pnl = snapshot["equity_usd"] - _num(account.get("daily_start_equity_usd"))
    closed = state["closed"]
    accounted_closed = [p for p in closed if p.get("accounting_status") == "ACCOUNTED"]
    # Persist every account-level mark so maximum drawdown captures the
    # worst observed open-position equity, including troughs before recovery.
    if "equity_history" not in state:
        realized_equity = _num(account.get("initial_equity_usd"), INITIAL_EQUITY_USD)
        baseline_peak = realized_equity
        for row in state["closed"]:
            if isinstance(row, dict) and row.get("accounting_status") == "ACCOUNTED":
                pnl = _num(row.get("net_pnl_usd"), float("nan"))
                if math.isfinite(pnl):
                    realized_equity += pnl
                    baseline_peak = max(baseline_peak, realized_equity)
        state["equity_history_baseline_peak_usd"] = round(baseline_peak, 8)
        state["equity_history"] = []
    # A mark-to-market sample is valid only when every accounted open position
    # has a fresh quote in this update. Otherwise the aggregate would mix fresh
    # prices with stale last_price values and could conceal an equity trough.
    if not stale_open_position:
        state["equity_history"].append({"at": now, "equity_usd": snapshot["equity_usd"]})
    state["_mark_to_market_complete"] = not stale_open_position
    performance = calculate_performance_metrics(state)
    state.pop("_mark_to_market_complete", None)
    wins = sum(_num(p.get("net_pnl_usd")) > 0 for p in accounted_closed)
    losses = sum(_num(p.get("net_pnl_usd")) <= 0 for p in accounted_closed)
    # Never publish mixed-age mark-to-market values as current account metrics.
    account["current_equity_usd"] = snapshot["equity_usd"] if not stale_open_position else None
    account["daily_pnl_usd"] = round(daily_pnl, 8) if not stale_open_position else None
    account["used_margin_usd"] = snapshot["used_margin_usd"]
    account["available_margin_usd"] = snapshot["available_margin_usd"] if not stale_open_position else None
    account["account_updated_at"] = now
    state["updated_at"] = now
    state["summary"] = {
        "open_count": len(state["open"]),
        "closed_count": len(closed),
        "accounted_closed_count": len(accounted_closed),
        "legacy_closed_count": len(closed) - len(accounted_closed),
        "win_count": wins,
        "loss_count": losses,
        "performance": performance,
        "orders_enabled": False,
        "account": {
            **(snapshot if not stale_open_position else {
                "realized_pnl_usd": snapshot["realized_pnl_usd"],
                "unrealized_gross_pnl_usd": None,
                "estimated_exit_fees_usd": None,
                "unrealized_net_pnl_usd": None,
                "equity_usd": None,
                "used_margin_usd": snapshot["used_margin_usd"],
                "available_margin_usd": None,
            }),
            "initial_equity_usd": round(_num(account.get("initial_equity_usd")), 8),
            "daily_pnl_usd": round(daily_pnl, 8) if not stale_open_position else None,
            "daily_loss_reserved_open_risk_usd": round(reserved_open_risk, 8),
            "daily_risk_used_usd": round(daily_risk_used, 8) if not stale_open_position else None,
            "mark_to_market_complete": not stale_open_position,
            "stop_monitoring_complete": not stale_open_position,
            "daily_loss_limit_usd": round(daily_limit, 8),
            "daily_loss_blocked": daily_blocked or stale_open_position,
            "legacy_reconciliation_required": reconciliation_blocked,
            "risk_per_trade_pct": RISK_PER_TRADE_PCT,
            "max_leverage": MAX_LEVERAGE,
            "taker_fee_rate": fee_rate if "fee_rate" in locals() else TAKER_FEE_RATE,
            "max_open_positions": MAX_OPEN,
        },
    }
    _save(state)
    return state
