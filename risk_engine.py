"""Deterministic risk gate for the exchange-free paper simulator."""
from __future__ import annotations

MAX_ACCOUNT_RISK_PCT = 1.0
MAX_LEVERAGE = 4.0
MAX_STOP_LOSS_PCT = 3.0
MIN_TAKE_PROFIT_PCT = 6.0
MAX_ADVERSE_CALIBRATION = -5.0


def evaluate(plan: dict) -> dict:
    risk = plan.get("risk") or {}
    blockers = []
    try:
        account_risk = float(risk.get("max_account_risk_pct") or 0)
        leverage = float(risk.get("leverage_cap") or 0)
        price = float(plan.get("price_usd") or 0)
        stop_pct = abs(float(risk.get("stop_loss_pct") or 0))
        take_pct = abs(float(risk.get("take_profit_1_pct") or risk.get("take_profit_pct") or 0))
        exit_pressure = float(plan.get("wallet_exit_pressure") or 0)
    except (TypeError, ValueError):
        account_risk = leverage = price = stop_pct = take_pct = 0.0
        exit_pressure = 100.0
        blockers.append("invalid_numeric_risk_input")
    if plan.get("state") != "PAPER_READY":
        blockers.append("not_paper_ready")
    if price <= 0:
        blockers.append("invalid_price")
    if account_risk <= 0 or account_risk > MAX_ACCOUNT_RISK_PCT:
        blockers.append("account_risk_out_of_bounds")
    if leverage <= 0 or leverage > MAX_LEVERAGE:
        blockers.append("leverage_cap_out_of_bounds")
    if stop_pct <= 0 or stop_pct > MAX_STOP_LOSS_PCT:
        blockers.append("stop_loss_out_of_bounds")
    if take_pct < MIN_TAKE_PROFIT_PCT:
        blockers.append("take_profit_below_minimum")
    if exit_pressure >= 60:
        blockers.append("high_exit_pressure")
    calibration_status = str(plan.get("wallet_calibration_status") or "UNAVAILABLE")
    try:
        calibration_bonus = float(plan.get("wallet_calibration_bonus") or 0)
    except (TypeError, ValueError):
        calibration_bonus = 0.0
    if calibration_status == "MEASURABLE" and calibration_bonus <= MAX_ADVERSE_CALIBRATION:
        blockers.append("adverse_paper_calibration")
    return {
        "approved": not blockers, "blockers": blockers,
        "risk_pct": account_risk, "leverage_cap": leverage,
        "mode": "PAPER_ONLY", "orders_enabled": False,
        "wallet_intel": {
            "long_term_proven": int(plan.get("wallet_longterm_proven") or 0),
            "profile_score": float(plan.get("wallet_profile_score") or 0),
            "calibration_bonus": calibration_bonus,
            "calibration_status": calibration_status,
        },
    }


def filter_plans(plans: list[dict]) -> list[dict]:
    return [plan for plan in plans if evaluate(plan)["approved"]]
