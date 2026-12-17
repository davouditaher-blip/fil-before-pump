"""Deterministic fail-closed risk gate for the exchange-free paper simulator."""
from __future__ import annotations

import math

MAX_ACCOUNT_RISK_PCT = 1.0
MAX_LEVERAGE = 4.0
MAX_STOP_LOSS_PCT = 3.0
MIN_TAKE_PROFIT_PCT = 6.0
MAX_ADVERSE_CALIBRATION = -5.0


def _finite(value, default=0.0):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number if math.isfinite(number) else default


def evaluate(plan: dict) -> dict:
    blockers = []
    if not isinstance(plan, dict):
        plan = {}
        blockers.append("invalid_plan")
    risk = plan.get("risk")
    if not isinstance(risk, dict):
        risk = {}
        blockers.append("invalid_risk_object")

    account_risk = _finite(risk.get("max_account_risk_pct"), -1.0)
    leverage = _finite(risk.get("leverage_cap"), -1.0)
    price = _finite(plan.get("price_usd"), -1.0)
    stop_pct = _finite(risk.get("stop_loss_pct"), -1.0)
    take_1_pct = _finite(risk.get("take_profit_1_pct", risk.get("take_profit_pct")), -1.0)
    take_2_pct = _finite(risk.get("take_profit_2_pct", take_1_pct), -1.0)
    exit_pressure = _finite(plan.get("wallet_exit_pressure"), 100.0)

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
    if take_1_pct < MIN_TAKE_PROFIT_PCT or take_2_pct < MIN_TAKE_PROFIT_PCT:
        blockers.append("take_profit_below_minimum")
    if take_2_pct < take_1_pct:
        blockers.append("take_profit_order_invalid")
    if exit_pressure < 0 or exit_pressure >= 60 or exit_pressure > 100:
        blockers.append("high_or_invalid_exit_pressure")

    calibration_status = str(plan.get("wallet_calibration_status") or "UNAVAILABLE")
    calibration_bonus = _finite(plan.get("wallet_calibration_bonus"), 0.0)
    if calibration_status == "MEASURABLE" and calibration_bonus <= MAX_ADVERSE_CALIBRATION:
        blockers.append("adverse_paper_calibration")

    return {
        "approved": not blockers,
        "blockers": blockers,
        "risk_pct": account_risk,
        "leverage_cap": leverage,
        "mode": "PAPER_ONLY",
        "orders_enabled": False,
        "wallet_intel": {
            "long_term_proven": int(_finite(plan.get("wallet_longterm_proven"), 0)),
            "profile_score": _finite(plan.get("wallet_profile_score"), 0),
            "calibration_bonus": calibration_bonus,
            "calibration_status": calibration_status,
        },
    }


def filter_plans(plans: list[dict]) -> list[dict]:
    return [plan for plan in plans if evaluate(plan)["approved"]]
