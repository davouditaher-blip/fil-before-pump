"""Read-only futures-first pre-pump scoring.

This module scores evidence already collected by scanner.py. Missing provider
fields are never fabricated: unavailable buckets contribute zero and coverage
is reported separately. It never creates or submits exchange orders.
"""
from __future__ import annotations

import math
from typing import Any

BUCKET_CAPS = {
    "wallet": 30.0,
    "volume_flow": 25.0,
    "futures": 20.0,
    "accumulation": 15.0,
    "fundamentals": 10.0,
}
SCORE_MAX = 100.0
TIERS = (
    (85.0, "ELITE_CANDIDATE"),
    (75.0, "STRONG_CANDIDATE"),
    (65.0, "EARLY_CANDIDATE"),
    (50.0, "WATCHLIST"),
)


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _clamp(value: float, maximum: float) -> float:
    return round(max(0.0, min(maximum, value)), 2)


def _wallet(result: dict[str, Any]) -> tuple[float, dict[str, Any], bool]:
    score = _number(result.get("wallet_conviction_score"))
    source_present = bool(
        result.get("gmgn")
        or result.get("wallet_provider")
        or result.get("wallet")
        or result.get("radar_wallet_count") is not None
        or int(result.get("wallet_profile_wallet_count") or 0) > 0
        or result.get("wallet_conviction_wallets")
    )
    if score is None or not source_present:
        return 0.0, {"available": False}, False
    active = int(result.get("wallet_unique_active_count") or 0)
    proven = int(result.get("wallet_unique_proven_count") or 0)
    shared = int(result.get("wallet_unique_shared_count") or 0)
    exits = _number(result.get("wallet_exit_pressure"))
    return _clamp(score, 30.0), {
        "available": True,
        "conviction_score": round(score, 2),
        "active_wallets": active,
        "proven_wallets": proven,
        "shared_wallets": shared,
        "exit_pressure_pct": exits,
        "historical_pre_pump_proof_rate": result.get("wallet_pre_pump_proof_rate"),
    }, True


def _volume(result: dict[str, Any]) -> tuple[float, dict[str, Any], bool]:
    changes = result.get("vol_changes") or {}
    one = _number(changes.get("1d"))
    two = _number(changes.get("2d"))
    if one is None and two is None:
        return 0.0, {"available": False, "1d_pct": None, "2d_pct": None}, False

    score = 0.0
    for value, cap in ((one, 12.0), (two, 10.0)):
        if value is None:
            continue
        if value >= 25:
            score += cap
        elif value >= 10:
            score += cap * 0.8
        elif value >= 5:
            score += cap * 0.6
        elif value >= 2:
            score += cap * 0.4
        elif value > 0:
            score += cap * 0.2
    if one is not None and two is not None and one > 0 and one >= two:
        score += 3.0
    return _clamp(score, 25.0), {
        "available": True, "1d_pct": one, "2d_pct": two,
        "fresh_acceleration": bool(one is not None and two is not None and one > 0 and one >= two),
    }, True


def _futures(result: dict[str, Any]) -> tuple[float, dict[str, Any], bool]:
    data = result.get("futures_derivatives") or {}
    score = 0.0
    oi_change = _number(data.get("open_interest_change_pct"))
    oi_current = _number(data.get("open_interest_usd"))
    funding = _number(data.get("funding_rate"))
    taker_ratio = _number(data.get("taker_buy_sell_ratio"))
    exchange_count = int(data.get("exchange_count") or 0)
    if oi_change is None and oi_current is None and funding is None and taker_ratio is None and exchange_count < 2:
        return 0.0, {"available": False}, False

    if oi_change is not None:
        if oi_change >= 10:
            score += 7
        elif oi_change >= 5:
            score += 5
        elif oi_change >= 1:
            score += 3
        elif oi_change >= 0:
            score += 1

    if funding is not None:
        absolute = abs(funding)
        if absolute <= 0.0003:
            score += 5
        elif absolute <= 0.0005:
            score += 3
        elif absolute <= 0.001:
            score += 1
        # Extreme positive funding is deliberately not rewarded.

    if taker_ratio is not None:
        if taker_ratio >= 1.2:
            score += 4
        elif taker_ratio >= 1.05:
            score += 3
        elif taker_ratio >= 0.95:
            score += 2

    if exchange_count >= 3:
        score += 4
    elif exchange_count == 2:
        score += 3
    elif exchange_count == 1:
        score += 1

    return _clamp(score, 20.0), {
        "available": True,
        "open_interest_change_pct": oi_change,
        "open_interest_usd": oi_current,
        "funding_rate": funding,
        "taker_buy_sell_ratio": taker_ratio,
        "exchange_count": exchange_count,
        "source": data.get("source"),
        "observed_at": data.get("observed_at"),
    }, True


def _accumulation(result: dict[str, Any]) -> tuple[float, dict[str, Any], bool]:
    change = _number(result.get("futures_change24"))
    volume = result.get("vol_changes") or {}
    one = _number(volume.get("1d"))
    two = _number(volume.get("2d"))
    week = _number(result.get("ch7"))
    if change is None and one is None and two is None:
        return 0.0, {"available": False}, False

    score = 0.0
    if change is not None:
        if -2.0 <= change <= 3.0:
            score += 6
        elif -5.0 <= change <= 6.0:
            score += 4
        elif -8.0 <= change <= 8.0:
            score += 2
        elif change > 15.0:
            score -= 2
    if one is not None and one >= 5 and change is not None and change <= 8:
        score += 4
    elif two is not None and two >= 5 and change is not None and change <= 8:
        score += 3
    if week is not None:
        if week <= 15:
            score += 3
        elif week <= 25:
            score += 1
        elif week > 40:
            score -= 2
    if change is not None and change < -8:
        score -= 2
    return _clamp(score, 15.0), {
        "available": True, "futures_change24_pct": change,
        "volume_1d_pct": one, "volume_2d_pct": two, "spot_context_7d_pct": week,
        "early_price_state": bool(change is not None and change <= 8),
    }, True


def _fundamentals(result: dict[str, Any]) -> tuple[float, dict[str, Any], bool]:
    quote = result.get("quote") or {}
    metadata = result.get("coin_metadata") or {}
    market_cap = _number(quote.get("market_cap"))
    futures_volume = _number(result.get("current_volume"))
    circulating = _number(metadata.get("circulating_supply"))
    total = _number(metadata.get("total_supply"))
    maximum = _number(metadata.get("max_supply"))

    score = 0.0
    observed = 0
    if market_cap is not None and market_cap > 0:
        observed += 1
        if 20_000_000 <= market_cap <= 5_000_000_000:
            score += 3
        elif market_cap > 0:
            score += 1
    if futures_volume is not None and market_cap and market_cap > 0:
        observed += 1
        turnover = futures_volume / market_cap
        if 0.02 <= turnover <= 0.50:
            score += 3
        elif 0.005 <= turnover < 0.02 or 0.50 < turnover <= 1.0:
            score += 2
        elif turnover > 1.0:
            score += 1
    if circulating is not None and total is not None and total > 0:
        observed += 1
        ratio = circulating / total
        score += 2 if ratio >= 0.5 else 1 if ratio >= 0.25 else 0
    if maximum is not None and total is not None and maximum > 0:
        observed += 1
        dilution = maximum / max(total, 1e-12)
        score += 2 if dilution <= 1.25 else 1 if dilution <= 2 else 0
    return _clamp(score, 10.0), {
        "available": observed > 0,
        "market_cap_usd": market_cap,
        "futures_volume_usd": futures_volume,
        "circulating_to_total_supply": (circulating / total) if circulating is not None and total and total > 0 else None,
        "max_to_total_supply": (maximum / total) if maximum is not None and total and total > 0 else None,
        "observed_fields": observed,
    }, observed > 0


def score_candidate(result: dict[str, Any]) -> dict[str, Any]:
    """Attach the futures-only pre-pump score and evidence coverage to result."""
    functions = {
        "wallet": _wallet,
        "volume_flow": _volume,
        "futures": _futures,
        "accumulation": _accumulation,
        "fundamentals": _fundamentals,
    }
    components: dict[str, float] = {}
    evidence: dict[str, Any] = {}
    available = 0
    for name, function in functions.items():
        score, detail, is_available = function(result)
        components[name] = score
        evidence[name] = detail
        available += int(is_available)

    total = round(sum(components.values()), 1)
    coverage = round(available / len(functions) * 100, 1)
    tier = next((name for threshold, name in TIERS if total >= threshold), "REJECTED")
    change = _number(result.get("futures_change24"))
    week = _number(result.get("ch7"))
    late = bool((change is not None and change >= 15) or (week is not None and week >= 40))
    if late:
        state = "LATE_MOVE"
    elif total >= 75 and coverage >= 80 and components["wallet"] >= 12 and components["futures"] >= 5:
        state = "PRE_PUMP_STRONG"
    elif total >= 65 and coverage >= 60 and components["wallet"] >= 8:
        state = "PRE_PUMP_WATCH"
    elif coverage < 40:
        state = "INSUFFICIENT_DATA"
    else:
        state = "WATCH"

    result["pre_pump_score"] = total
    result["pre_pump_tier"] = tier
    result["pre_pump_state"] = state
    result["pre_pump_components"] = components
    result["pre_pump_evidence"] = evidence
    result["pre_pump_coverage_pct"] = coverage
    result["pre_pump_orders_enabled"] = False
    return result
