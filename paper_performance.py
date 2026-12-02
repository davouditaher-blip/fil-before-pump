"""Account-aware, read-only analytics for the wallet-first paper pipeline.

Account performance is calculated only from trades explicitly marked ACCOUNTED
by paper_trading.py and uses net USD PnL after both fees. Legacy percentage-only
trades remain visible in a separate diagnostic section and never contaminate the
new account's win rate or profitability metrics.
"""
from __future__ import annotations

import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

STATE = Path("paper_trades.json")
OUT = Path("paper_performance.json")
SCHEMA_VERSION = 2
MIN_ACCOUNTED_SAMPLE = 20


def _num(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError):
        return default


def _safe_round(value: float | None, digits: int = 8) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return round(value, digits)


def _read_state() -> dict[str, Any]:
    if not STATE.exists():
        return {}
    try:
        data = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"refusing to report from unreadable paper state: {STATE}") from exc
    if not isinstance(data, dict):
        raise RuntimeError("refusing to report from invalid paper state root")
    if data.get("mode", "PAPER_ONLY") != "PAPER_ONLY" or data.get("orders_enabled") is True:
        raise RuntimeError("performance report accepts PAPER_ONLY state with orders disabled")
    if not isinstance(data.get("closed", []), list) or not isinstance(data.get("open", []), list):
        raise RuntimeError("paper state has invalid open/closed collections")
    return data


def _stats_from_percentages(trades: list[dict[str, Any]]) -> dict[str, Any]:
    values = [_num(trade.get("pnl_pct")) for trade in trades]
    winners = [value for value in values if value > 0]
    losers = [value for value in values if value <= 0]
    total = len(values)
    return {
        "closed_trades": total,
        "wins": len(winners),
        "losses": len(losers),
        "win_rate_pct": _safe_round(len(winners) / total * 100, 4) if total else None,
        "avg_pnl_pct": _safe_round(sum(values) / total, 4) if total else None,
        "avg_winner_pct": _safe_round(sum(winners) / len(winners), 4) if winners else None,
        "avg_loser_pct": _safe_round(sum(losers) / len(losers), 4) if losers else None,
    }


def _max_drawdown(initial_equity: float, trades: list[dict[str, Any]]) -> float | None:
    if initial_equity <= 0 or not trades:
        return None
    ordered = sorted(
        trades,
        key=lambda trade: str(trade.get("exit_time") or trade.get("exit_timestamp") or ""),
    )
    equity = initial_equity
    peak = initial_equity
    worst = 0.0
    for trade in ordered:
        equity += _num(trade.get("net_pnl_usd"))
        peak = max(peak, equity)
        if peak > 0:
            worst = max(worst, (peak - equity) / peak * 100.0)
    return _safe_round(worst, 4)


def build(data: dict[str, Any] | None = None, *, write: bool = True) -> dict[str, Any]:
    """Build account metrics; optionally persist only the derived report."""
    if data is None:
        data = _read_state()
    if not isinstance(data, dict):
        raise ValueError("paper state must be a mapping")
    if data.get("mode", "PAPER_ONLY") != "PAPER_ONLY" or data.get("orders_enabled") is True:
        raise ValueError("performance analytics refuses non-paper or execution-enabled state")

    closed = data.get("closed") or []
    opened = data.get("open") or []
    if not isinstance(closed, list) or not isinstance(opened, list):
        raise ValueError("paper state open/closed collections must be lists")
    if any(not isinstance(trade, dict) for trade in closed + opened):
        raise ValueError("paper state contains a non-object trade record")

    accounted = [
        trade for trade in closed
        if trade.get("accounting_status") == "ACCOUNTED"
        and "net_pnl_usd" in trade
    ]
    accounted_ids = {id(trade) for trade in accounted}\n    legacy = [trade for trade in closed if id(trade) not in accounted_ids]
    net_values = [_num(trade.get("net_pnl_usd")) for trade in accounted]
    winners = [trade for trade in accounted if _num(trade.get("net_pnl_usd")) > 0]
    losers = [trade for trade in accounted if _num(trade.get("net_pnl_usd")) <= 0]
    gross_profit = sum(_num(trade.get("net_pnl_usd")) for trade in winners)
    gross_loss = abs(sum(_num(trade.get("net_pnl_usd")) for trade in losers))
    fees_closed = sum(
        _num(trade.get("entry_fee_usd")) + _num(trade.get("exit_fee_usd"))
        for trade in accounted
    )
    initial_equity = None
    account_metrics: dict[str, Any] = {
        "status": "NOT_INITIALIZED",
        "initial_equity_usd": None,
        "current_equity_usd": None,
        "realized_pnl_usd": None,
        "unrealized_net_pnl_usd": None,
        "daily_pnl_usd": None,
        "daily_loss_limit_usd": None,
        "daily_loss_blocked": None,
        "used_margin_usd": None,
        "available_margin_usd": None,
    }

    account = data.get("account") if isinstance(data.get("account"), dict) else None
    summary_account = (
        data.get("summary", {}).get("account")
        if isinstance(data.get("summary"), dict)
        and isinstance(data.get("summary", {}).get("account"), dict)
        else {}
    )
    if account:
        initial_equity = _num(account.get("initial_equity_usd"))
        if initial_equity > 0:
            current_equity = _num(
                summary_account.get("equity_usd"),
                initial_equity
                + _num(account.get("realized_pnl_usd"))
                + _num(summary_account.get("unrealized_net_pnl_usd")),
            )
            account_metrics = {
                "status": "INITIALIZED",
                "initial_equity_usd": _safe_round(initial_equity),
                "current_equity_usd": _safe_round(current_equity),
                "realized_pnl_usd": _safe_round(_num(account.get("realized_pnl_usd"))),
                "unrealized_net_pnl_usd": _safe_round(
                    _num(summary_account.get("unrealized_net_pnl_usd"))
                ),
                "daily_pnl_usd": _safe_round(
                    _num(account.get("daily_pnl_usd"), _num(summary_account.get("daily_pnl_usd")))
                ),
                "daily_loss_limit_usd": _safe_round(
                    _num(account.get("daily_loss_limit_usd"), _num(summary_account.get("daily_loss_limit_usd")))
                ),
                "daily_loss_blocked": summary_account.get("daily_loss_blocked"),
                "used_margin_usd": _safe_round(
                    _num(account.get("used_margin_usd"), _num(summary_account.get("used_margin_usd")))
                ),
                "available_margin_usd": _safe_round(
                    _num(account.get("available_margin_usd"), _num(summary_account.get("available_margin_usd")))
                ),
            }

    profit_factor = gross_profit / gross_loss if gross_loss > 0 else None
    accounted_count = len(accounted)
    total_net = sum(net_values)
    total_fees = fees_closed + sum(_num(trade.get("entry_fee_usd")) for trade in opened)
    current_equity = account_metrics["current_equity_usd"]
    account_return = (
        (current_equity - initial_equity) / initial_equity * 100.0
        if initial_equity and current_equity is not None else None
    )
    result = {
        "schema_version": SCHEMA_VERSION,
        "mode": "PAPER_ONLY",
        "performance_basis": "ACCOUNTED_NET_USD_ONLY",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "orders_enabled": False,
        "closed_trades": len(closed),
        "accounted_closed_trades": accounted_count,
        "legacy_closed_trades": len(legacy),
        "wins": len(winners),
        "losses": len(losers),
        "win_rate_pct": _safe_round(len(winners) / accounted_count * 100.0, 4) if accounted_count else None,
        "net_pnl_usd": _safe_round(total_net),
        "gross_profit_usd": _safe_round(gross_profit),
        "gross_loss_usd": _safe_round(gross_loss),
        "fees_paid_closed_usd": _safe_round(fees_closed),
        "fees_paid_total_including_open_entry_usd": _safe_round(total_fees),
        "profit_factor": _safe_round(profit_factor, 4),
        "expectancy_net_usd_per_trade": _safe_round(total_net / accounted_count) if accounted_count else None,
        "average_winner_net_usd": _safe_round(
            sum(_num(trade.get("net_pnl_usd")) for trade in winners) / len(winners)
        ) if winners else None,
        "average_loser_net_usd": _safe_round(
            sum(_num(trade.get("net_pnl_usd")) for trade in losers) / len(losers)
        ) if losers else None,
        "closed_trade_return_on_initial_equity_pct": _safe_round(
            total_net / initial_equity * 100.0
        ) if initial_equity else None,
        "account_return_pct": _safe_round(account_return, 4),
        "max_closed_trade_drawdown_pct": _max_drawdown(initial_equity or 0.0, accounted),
        "account": account_metrics,
        "open_positions": len(opened),
        "accounted_open_positions": sum(
            1 for trade in opened
            if trade.get("accounting_version") == 1 and _num(trade.get("quantity")) > 0
        ),
        "wallet_evidence": {
            "proven_entry_trades": sum(1 for trade in accounted if _num(trade.get("wallet_proven")) > 0),
            "shared_entry_trades": sum(1 for trade in accounted if _num(trade.get("wallet_shared")) > 0),
            "high_conviction_entries": sum(
                1 for trade in accounted if _num(trade.get("wallet_conviction_score")) >= 18
            ),
        },
        "legacy_diagnostic_only": {
            **_stats_from_percentages(legacy),
            "status": "NOT_ACCOUNTED_NOT_USED_FOR_ACCOUNT_PROFITABILITY",
        },
        "sample_status": "INSUFFICIENT_SAMPLE" if accounted_count < MIN_ACCOUNTED_SAMPLE else "MEASURABLE",
        "minimum_accounted_sample": MIN_ACCOUNTED_SAMPLE,
    }

    if write:
        temporary = OUT.with_name(OUT.name + ".tmp")
        payload = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(OUT)
    return result


if __name__ == "__main__":
    print(json.dumps(build(), ensure_ascii=False, indent=2))
