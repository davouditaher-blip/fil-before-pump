"""Exchange-free, fail-closed paper simulator with explicit risk and fee accounting."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from risk_engine import evaluate

STATE_FILE = Path("paper_trades.json")
INITIAL_EQUITY_USDT = 100.0
MAX_HISTORY = 500
MAX_OPEN = 10
LEVERAGE = 4.0
RISK_PER_TRADE_PCT = 1.0
STOP_LOSS_PCT = 3.0
TAKE_PROFIT_PCT = 6.0
DAILY_LOSS_LIMIT_USDT = 3.0
TAKER_FEE_RATE = 0.0005


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _empty_state() -> dict[str, Any]:
    return {
        "mode": "PAPER_ONLY",
        "initial_equity_usdt": INITIAL_EQUITY_USDT,
        "equity_usdt": INITIAL_EQUITY_USDT,
        "open": [],
        "closed": [],
        "summary": {"orders_enabled": False},
    }


def _load() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return _empty_state()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"Refusing to overwrite unreadable paper state: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("open", []), list) or not isinstance(data.get("closed", []), list):
        raise ValueError("Refusing to overwrite malformed paper state")
    data.setdefault("mode", "PAPER_ONLY")
    data.setdefault("initial_equity_usdt", INITIAL_EQUITY_USDT)
    data.setdefault("equity_usdt", data["initial_equity_usdt"])
    data.setdefault("open", [])
    data.setdefault("closed", [])
    return data


def _save(state: dict[str, Any]) -> None:
    state["closed"] = state.get("closed", [])[-MAX_HISTORY:]
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def _daily_realized_pnl(state: dict[str, Any], day: str) -> float:
    return sum(
        _num(position.get("net_pnl_usdt"))
        for position in state.get("closed", [])
        if str(position.get("exit_time") or "").startswith(day)
    )


def _close(position: dict[str, Any], exit_price: float, reason: str, at: str) -> None:
    entry = _num(position.get("entry_price"))
    quantity = _num(position.get("quantity"))
    if entry <= 0 or quantity <= 0:
        raise ValueError("Paper position lacks valid entry/quantity; refusing to fabricate PnL")
    exit_notional = quantity * exit_price
    gross_pnl = quantity * (exit_price - entry)
    exit_fee = exit_notional * TAKER_FEE_RATE
    entry_fee = _num(position.get("entry_fee_usdt"))
    net_pnl = gross_pnl - entry_fee - exit_fee
    margin = max(_num(position.get("margin_usdt")), 1e-12)
    position.update({
        "status": "CLOSED",
        "exit_price": round(exit_price, 12),
        "exit_reason": reason,
        "exit_time": at,
        "gross_pnl_usdt": round(gross_pnl, 8),
        "entry_fee_usdt": round(entry_fee, 8),
        "exit_fee_usdt": round(exit_fee, 8),
        "fees_usdt": round(entry_fee + exit_fee, 8),
        "net_pnl_usdt": round(net_pnl, 8),
        "pnl_pct": round(net_pnl / margin * 100.0, 4),
        "pnl_multiple_of_risk": round(net_pnl / max(_num(position.get("risk_amount_usdt")), 1e-12), 4),
    })


def update(plans: list[dict], *, enabled: bool = False) -> dict[str, Any]:
    """Update the paper book only when caller explicitly opts in."""
    if not enabled:
        return {"mode": "PAPER_ONLY", "disabled": True, "orders_enabled": False, "summary": {"orders_enabled": False}}

    state = _load()
    prior_equity = _num(state.get("equity_usdt"), _num(state.get("initial_equity_usdt"), INITIAL_EQUITY_USDT))
    now = _now()
    today = now[:10]
    closed_this_update = []
    by_symbol = {str(plan.get("symbol") or "").upper(): plan for plan in plans if plan.get("symbol")}

    still_open = []
    for position in state["open"]:
        symbol = str(position.get("symbol") or "").upper()
        plan = by_symbol.get(symbol)
        current = _num((plan or {}).get("price_usd"))
        if current <= 0:
            still_open.append(position)
            continue
        position["last_price"] = current
        position["last_seen_at"] = now
        entry = _num(position.get("entry_price"))
        move = ((current - entry) / entry) * 100.0 if entry > 0 else 0.0
        position["mfe_pct"] = max(_num(position.get("mfe_pct")), move)
        position["mae_pct"] = min(_num(position.get("mae_pct")), move)
        reason = "STOP_LOSS" if current <= _num(position.get("stop_price")) else (
            "TAKE_PROFIT" if current >= _num(position.get("take_profit_price")) else None
        )
        if reason:
            _close(position, current, reason, now)
            state["closed"].append(position)
            closed_this_update.append(position)
        else:
            still_open.append(position)
    state["open"] = still_open

    equity = _num(state.get("equity_usdt"), INITIAL_EQUITY_USDT)
    daily_pnl = _daily_realized_pnl(state, today)
    open_symbols = {str(position.get("symbol") or "").upper() for position in state["open"]}
    for plan in plans:
        if len(state["open"]) >= MAX_OPEN:
            break
        symbol = str(plan.get("symbol") or "").upper()
        if not symbol or symbol in open_symbols:
            continue
        decision = evaluate(plan)
        if not decision["approved"]:
            continue
        if daily_pnl <= -DAILY_LOSS_LIMIT_USDT:
            break

        entry = _num(plan.get("price_usd"))
        risk = plan.get("risk") or {}
        stop_pct = abs(_num(risk.get("stop_loss_pct"), STOP_LOSS_PCT))
        take_pct = abs(_num(risk.get("take_profit_pct") or risk.get("take_profit_1_pct"), TAKE_PROFIT_PCT))
        risk_pct = min(_num(risk.get("max_account_risk_pct"), RISK_PER_TRADE_PCT), RISK_PER_TRADE_PCT)
        leverage = min(_num(risk.get("leverage_cap"), LEVERAGE), LEVERAGE)
        if entry <= 0 or stop_pct <= 0 or take_pct <= 0 or risk_pct <= 0 or leverage <= 0:
            continue

        risk_amount = equity * risk_pct / 100.0
        notional = min(risk_amount / (stop_pct / 100.0), equity * leverage)
        margin = notional / leverage
        quantity = notional / entry
        entry_fee = notional * TAKER_FEE_RATE
        if margin + entry_fee > equity:
            continue
        position = {
            "id": f"PT-{symbol}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S%f')}",
            "symbol": symbol,
            "rank": plan.get("rank"),
            "direction": "LONG_PAPER",
            "status": "OPEN",
            "entry_price": round(entry, 12),
            "entry_time": now,
            "quantity": round(quantity, 12),
            "notional_usdt": round(notional, 8),
            "margin_usdt": round(margin, 8),
            "leverage": leverage,
            "risk_amount_usdt": round(risk_amount, 8),
            "stop_loss_pct": stop_pct,
            "take_profit_pct": take_pct,
            "stop_price": round(entry * (1 - stop_pct / 100.0), 12),
            "take_profit_price": round(entry * (1 + take_pct / 100.0), 12),
            "entry_fee_usdt": round(entry_fee, 8),
            "wallet_conviction_score": plan.get("wallet_conviction_score"),
            "wallet_active": plan.get("wallet_active"),
            "wallet_proven": plan.get("wallet_proven"),
            "wallet_shared": plan.get("wallet_shared"),
            "signal_wallets": plan.get("signal_wallets") or [],
            "wallet_exit_pressure": plan.get("wallet_exit_pressure"),
            "fil_confluence_score": plan.get("fil_confluence_score"),
            "mfe_pct": 0.0,
            "mae_pct": 0.0,
            "created_at": now,
            "orders_enabled": False,
        }
        state["open"].append(position)
        open_symbols.add(symbol)

    state["equity_usdt"] = round(
        prior_equity + sum(_num(position.get("net_pnl_usdt")) for position in closed_this_update),
        8,
    )
    state["updated_at"] = now
    state["summary"] = {
        "open_count": len(state["open"]),
        "closed_count": len(state["closed"]),
        "win_count": sum(_num(position.get("net_pnl_usdt")) > 0 for position in state["closed"]),
        "loss_count": sum(_num(position.get("net_pnl_usdt")) <= 0 for position in state["closed"]),
        "equity_usdt": state["equity_usdt"],
        "daily_realized_pnl_usdt": round(_daily_realized_pnl(state, today), 8),
        "daily_loss_limit_usdt": DAILY_LOSS_LIMIT_USDT,
        "orders_enabled": False,
    }
    _save(state)
    return state
