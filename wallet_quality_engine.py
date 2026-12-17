"""Wallet Quality Intelligence engine for Fil Before Pump.

Read-only intelligence layer. It profiles provider-labelled GMGN observations
and never places trades. "Forward hit rate" is explicitly an observational
metric: it measures whether a qualified buy was followed by a >=10% observed
price expansion within 14 days on the same asset, not a realized trading PnL claim.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import wallet_history_validation as whv

HISTORY = Path("gmgn_wallet_history.json")
OUTPUT = Path("wallet_quality.json")
THRESHOLD_USD = 5000.0
LOOKAHEAD_SECONDS = 14 * 24 * 60 * 60
HIT_RETURN = 0.10


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _load() -> dict[str, list[dict[str, Any]]]:
    if not HISTORY.exists():
        return {}
    try:
        raw = json.loads(HISTORY.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        str(wallet): rows
        for wallet, rows in raw.items()
        if isinstance(rows, list)
    }


def _side(row: dict[str, Any]) -> str:
    return str(row.get("side") or row.get("type") or "").strip().lower()


def _ts(row: dict[str, Any]) -> int:
    """Event time of a row: trade time when known, observation time otherwise.

    ``timestamp`` is when a row was *seen*, which trails the actual trade by
    seconds to hours. Preferring it would move every entry forward and blur the
    forward-only windows this engine measures, so a real ``trade_timestamp``
    always wins. The fallbacks keep older rows working.
    """
    raw = row.get("trade_timestamp")
    if raw in (None, "", 0, "0"):
        raw = row.get("timestamp") or row.get("time") or row.get("ts")
    value = _int(raw)
    return value // 1000 if value > 10**12 else value


def _price(row: dict[str, Any]) -> float:
    return _num(row.get("price_usd") or row.get("price") or row.get("priceUsd"))


def _usd(row: dict[str, Any]) -> float:
    return _num(
        row.get("amount_usd")
        or row.get("usd")
        or row.get("value_usd")
        or row.get("valueUsd")
        or row.get("quote_usd")
        or row.get("quoteUsd")
    )


def _pnl(row: dict[str, Any]) -> float | None:
    for key in ("pnl_percent", "pnl_pct", "profit_percent", "return_pct"):
        if row.get(key) is not None:
            return _num(row.get(key))
    for key in ("pnl_usd", "realized_pnl_usd", "profit_usd"):
        if row.get(key) is not None:
            usd = _num(row.get(key))
            invested = _usd(row)
            if invested > 0:
                return usd / invested * 100.0
    return None


def _forward_hit_rate(buys: list[dict[str, Any]], rows: list[dict[str, Any]]) -> tuple[int, int]:
    attempts = hits = 0
    by_asset: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        identity = whv.asset_identity(row)
        if identity is not None:
            by_asset.setdefault(identity, []).append(row)

    for buy in buys:
        identity = whv.asset_identity(buy)
        entry = _price(buy)
        t0 = _ts(buy)
        if identity is None or entry <= 0 or t0 <= 0:
            continue
        future = [
            _price(r)
            for r in by_asset.get(identity, [])
            if _ts(r) > t0 and _ts(r) - t0 <= LOOKAHEAD_SECONDS and _price(r) > 0
        ]
        if not future:
            continue
        attempts += 1
        if max(future) >= entry * (1.0 + HIT_RETURN):
            hits += 1
    return attempts, hits


def _pre_pump_proof(qualified_buys: list[dict[str, Any]], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Replay observable wallet entries and measure early-entry evidence.

    This is an observational proof layer, not a trading PnL claim. For every
    >=$5K buy we only inspect rows timestamped after the entry and measure
    whether +10/+20/+30% was reached within 6/12/24 hours. MFE/MAE are also
    recorded from the same forward-only window.

    Forward observations are joined on canonical ``chain + contract address``
    rather than on the ticker. 1975 of the 7396 stored symbols map to more than
    one contract and one maps to 63, so a symbol join attributes another
    token's price move to this entry and reports fabricated wins and losses
    alike. Rows without a contract address carry no identity and are excluded
    rather than being attributed to an arbitrary asset.
    """
    by_asset: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        identity = whv.asset_identity(row)
        if identity is not None:
            by_asset.setdefault(identity, []).append(row)
    for identity in by_asset:
        by_asset[identity] = sorted(by_asset[identity], key=_ts)

    first_buy_by_asset: dict[tuple[str, str], int] = {}
    for buy in sorted(qualified_buys, key=_ts):
        identity = whv.asset_identity(buy)
        if identity is not None and identity not in first_buy_by_asset:
            first_buy_by_asset[identity] = _ts(buy)

    attempts = 0
    first_entry_attempts = 0
    hits = {6: {10: 0, 20: 0, 30: 0}, 12: {10: 0, 20: 0, 30: 0}, 24: {10: 0, 20: 0, 30: 0}}
    first_entry_hits = {6: 0, 12: 0, 24: 0}
    observations = []

    for buy in sorted(qualified_buys, key=_ts):
        identity = whv.asset_identity(buy)
        symbol = str(buy.get("symbol") or "").upper()
        entry = _price(buy)
        t0 = _ts(buy)
        if identity is None or entry <= 0 or t0 <= 0:
            continue
        future = [
            r for r in by_asset.get(identity, [])
            if _ts(r) > t0 and 0 < _ts(r) - t0 <= 24 * 3600 and _price(r) > 0
        ]
        if not future:
            continue
        attempts += 1
        is_first = t0 == first_buy_by_asset.get(identity)
        if is_first:
            first_entry_attempts += 1

        window_stats = {}
        for hours in (6, 12, 24):
            window = [r for r in future if _ts(r) - t0 <= hours * 3600]
            prices = [_price(r) for r in window if _price(r) > 0]
            if not prices:
                continue
            mfe = max(prices) / entry - 1.0
            mae = min(prices) / entry - 1.0
            window_stats[str(hours)] = {"mfe_pct": round(mfe * 100, 2), "mae_pct": round(mae * 100, 2)}
            for target in (10, 20, 30):
                if mfe >= target / 100:
                    hits[hours][target] += 1
            if is_first and mfe >= 0.10:
                first_entry_hits[hours] += 1

        observations.append({
            "symbol": symbol,
            "timestamp": t0,
            "price": entry,
            "first_qualified_entry": is_first,
            "windows": window_stats,
        })

    def rate(n: int, d: int) -> float | None:
        return round(n / d * 100.0, 1) if d else None

    return {
        "attempts": attempts,
        "first_entry_attempts": first_entry_attempts,
        "first_entry_rate": rate(first_entry_hits[24], first_entry_attempts),
        "hit_rates": {
            str(hours): {str(target): rate(hits[hours][target], attempts) for target in (10, 20, 30)}
            for hours in (6, 12, 24)
        },
        "first_entry_hit_rates": {
            str(hours): rate(first_entry_hits[hours], first_entry_attempts)
            for hours in (6, 12, 24)
        },
        "observations": observations[-100:],
    }


def _tier(score: float, proven: bool) -> str:
    if proven and score >= 80:
        return "A"
    if score >= 65:
        return "B"
    if score >= 45:
        return "C"
    return "D"


def build_profiles(data: dict[str, list[dict[str, Any]]] | None = None) -> dict[str, dict[str, Any]]:
    data = data if data is not None else _load()
    profiles: dict[str, dict[str, Any]] = {}

    for wallet, raw_rows in data.items():
        rows = [r for r in raw_rows if isinstance(r, dict)]
        qualified_buys = [r for r in rows if _side(r) == "buy" and _usd(r) >= THRESHOLD_USD]
        qualified_sells = [r for r in rows if _side(r) == "sell" and _usd(r) >= THRESHOLD_USD]
        if not qualified_buys:
            continue

        symbols = sorted({str(r.get("symbol") or "").upper() for r in qualified_buys if r.get("symbol")})
        sell_symbols = sorted({str(r.get("symbol") or "").upper() for r in qualified_sells if r.get("symbol")})

        # Holdings and repeated-asset counts use canonical chain+contract
        # identity. A ticker can refer to multiple unrelated contracts.
        by_asset: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for row in rows:
            identity = whv.asset_identity(row)
            if identity is not None:
                by_asset.setdefault(identity, []).append(row)

        active_assets = set()
        active_asset_identities = []
        asset_flow = {}
        for identity, asset_rows in by_asset.items():
            chain, address = identity
            asset_key = f"{chain}:{address}"
            symbol = next(
                (str(r.get("symbol") or "").upper() for r in asset_rows if r.get("symbol")),
                "",
            )
            buy_usd = sum(_usd(r) for r in asset_rows if _side(r) == "buy" and _usd(r) >= THRESHOLD_USD)
            sell_usd = sum(_usd(r) for r in asset_rows if _side(r) == "sell" and _usd(r) >= THRESHOLD_USD)
            net_usd = buy_usd - sell_usd
            asset_flow[asset_key] = {
                "chain": chain,
                "address": address,
                "symbol": symbol or None,
                "buy_usd": round(buy_usd, 2),
                "sell_usd": round(sell_usd, 2),
                "net_usd": round(net_usd, 2),
                "exit_ratio": round(sell_usd / buy_usd, 3) if buy_usd > 0 else None,
            }
            # An asset is still held only when qualified buy value exceeds
            # qualified sells for that exact contract on that exact chain.
            if buy_usd > sell_usd:
                active_asset_identities.append(asset_key)
                if symbol:
                    active_assets.add(symbol)

        asset_identities = sorted({
            f"{identity[0]}:{identity[1]}"
            for row in qualified_buys
            if (identity := whv.asset_identity(row)) is not None
        })

        attempts, hits = _forward_hit_rate(qualified_buys, rows)
        forward_hit_rate = round(hits / attempts * 100.0, 1) if attempts else None
        pre_pump = _pre_pump_proof(qualified_buys, rows)
        first_entry_rate = pre_pump.get("first_entry_rate")
        first_24_rate = (pre_pump.get("hit_rates") or {}).get("24", {}).get("10")

        pnl_rows = [p for p in (_pnl(r) for r in qualified_sells) if p is not None]
        realized_win_rate = (
            round(sum(1 for p in pnl_rows if p > 0) / len(pnl_rows) * 100.0, 1)
            if pnl_rows else None
        )

        buy_usd = sum(_usd(r) for r in qualified_buys)
        sell_usd = sum(_usd(r) for r in qualified_sells)
        repeat_bonus = min(20.0, max(0.0, (len(asset_identities) - 1) * 5.0))
        capital_score = min(20.0, (buy_usd / 25000.0) * 20.0)
        activity_score = min(20.0, len(qualified_buys) * 3.0)
        hit_score = (forward_hit_rate / 100.0 * 30.0) if forward_hit_rate is not None else 0.0
        realized_score = (realized_win_rate / 100.0 * 10.0) if realized_win_rate is not None else 0.0

        pre_pump_bonus = 0.0
        if first_entry_rate is not None:
            pre_pump_bonus += min(10.0, first_entry_rate / 10.0)
        if first_24_rate is not None:
            pre_pump_bonus += min(5.0, first_24_rate / 20.0)
        score = round(min(100.0, activity_score + capital_score + repeat_bonus + hit_score + realized_score + pre_pump_bonus), 1)
        # The single canonical PROVEN definition is owned by
        # wallet_history_validation: >=3 observed entries, >=2 genuine 2x
        # successes, and >=60% win rate. The 10%/14d quality score above is
        # useful ranking context but is not proof of a pre-pump edge.
        historical_proof = whv.reconstruct_wallet(wallet, rows)
        proven = bool(historical_proof.get("proven"))

        profiles[wallet] = {
            "wallet": wallet,
            "qualified_buys": len(qualified_buys),
            "qualified_buy_usd": round(buy_usd, 2),
            "qualified_sells": len(qualified_sells),
            "qualified_sell_usd": round(sell_usd, 2),
            "assets": symbols,
            "sell_assets": sell_symbols,
            "active_assets": sorted(active_assets),
            "active_asset_identities": sorted(active_asset_identities),
            "asset_identities": asset_identities,
            "asset_flow": asset_flow,
            "repeat_asset_count": len(asset_identities),
            "forward_14d_attempts": attempts,
            "forward_14d_hits": hits,
            "forward_14d_hit_rate": forward_hit_rate,
            "pre_pump_proof": pre_pump,
            "pre_pump_first_entry_rate": first_entry_rate,
            "pre_pump_24h_10pct_rate": first_24_rate,
            "historical_proof": historical_proof,
            "historical_observed_entries": historical_proof.get("observed_opportunities", 0),
            "historical_successful_entries": historical_proof.get("successful_pre_pump_entries", 0),
            "historical_win_rate": historical_proof.get("pre_pump_win_rate"),
            "historical_proof_status": historical_proof.get("history_class"),
            "realized_sell_observations": len(pnl_rows),
            "realized_win_rate": realized_win_rate,
            "quality_score": score,
            "quality_tier": _tier(score, proven),
            "proven_pre_pump_wallet": proven,
        }

    return profiles


def save_profiles(profiles: dict[str, dict[str, Any]]) -> None:
    OUTPUT.write_text(
        json.dumps(profiles, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )


def load_profiles() -> dict[str, dict[str, Any]]:
    if not OUTPUT.exists():
        return {}
    try:
        raw = json.loads(OUTPUT.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def build_profiles_from_disk() -> dict[str, dict[str, Any]]:
    profiles = build_profiles()
    save_profiles(profiles)
    return profiles


def run_quality_scan() -> None:
    profiles = build_profiles_from_disk()
    proven = sum(1 for p in profiles.values() if p.get("proven_pre_pump_wallet"))
    tier_a = sum(1 for p in profiles.values() if p.get("quality_tier") == "A")
    print(
        f"wallet quality profiles: {len(profiles)} | "
        f"proven pre-pump: {proven} | tier A: {tier_a}"
    )


def run_integrated_scanner() -> None:
    """Run the existing wallet-first scanner with quality intelligence attached."""
    import wallet_enhancement

    profiles = load_profiles()
    profiles_by_identity = {
        whv.wallet_identity(key): value
        for key, value in profiles.items()
        if whv.wallet_identity(key)
    }
    original_apply = wallet_enhancement.scanner.apply_wallet_signals

    def quality_apply(result: dict[str, Any], layer: dict[str, Any] | None):
        if layer:
            accumulating = layer.get("accumulating_wallets") or []
            quality_wallets = []
            proven_wallets = []
            for item in accumulating:
                wallet = str(item.get("wallet") or "")
                profile = profiles.get(wallet) or profiles_by_identity.get(whv.wallet_identity(wallet))
                if not profile:
                    continue
                row = {
                    "wallet": wallet,
                    "quality_score": profile.get("quality_score"),
                    "quality_tier": profile.get("quality_tier"),
                    "proven_pre_pump_wallet": bool(profile.get("proven_pre_pump_wallet")),
                    "forward_14d_hit_rate": profile.get("forward_14d_hit_rate"),
                    "pre_pump_first_entry_rate": profile.get("pre_pump_first_entry_rate"),
                    "pre_pump_24h_10pct_rate": profile.get("pre_pump_24h_10pct_rate"),
                    "pre_pump_proof_attempts": (profile.get("pre_pump_proof") or {}).get("attempts", 0),
                    "qualified_buy_usd": profile.get("qualified_buy_usd"),
                    "active_assets": profile.get("active_assets", []),
                }
                quality_wallets.append(row)
                if row["proven_pre_pump_wallet"]:
                    proven_wallets.append(row)

            layer["quality_wallets"] = quality_wallets
            layer["proven_quality_wallets"] = proven_wallets
            layer["quality_wallet_count"] = len(quality_wallets)
            layer["proven_quality_wallet_count"] = len(proven_wallets)
            layer["quality_wallet_score_avg"] = (
                round(
                    sum(float(x.get("quality_score") or 0) for x in quality_wallets)
                    / len(quality_wallets),
                    1,
                )
                if quality_wallets else None
            )

        result = original_apply(result, layer)
        if layer:
            q = int(layer.get("quality_wallet_count", 0) or 0)
            p = int(layer.get("proven_quality_wallet_count", 0) or 0)
            # Quality evidence is scored centrally by scanner.wallet_conviction_signals()
            # to prevent the same wallet being rewarded again by Radar/Clustering.
            result["quality_wallet_count"] = q
            result["proven_quality_wallet_count"] = p
            result["quality_wallet_score_avg"] = layer.get("quality_wallet_score_avg")
            result["quality_wallets"] = layer.get("quality_wallets", [])
        return result

    wallet_enhancement.scanner.apply_wallet_signals = quality_apply
    print(
        "🐋 Wallet Quality Intelligence attached: "
        ">= $5K buys + forward 14d hit-rate + active assets + "
        "proven-wallet evidence. Read-only; no trade execution."
    )
    wallet_enhancement.scanner.main()

    refreshed = build_profiles_from_disk()
    proven = sum(1 for p in refreshed.values() if p.get("proven_pre_pump_wallet"))
    print(
        f"wallet quality refreshed: {len(refreshed)} profiles | "
        f"proven pre-pump: {proven}"
    )


if __name__ == "__main__":
    profiles = build_profiles_from_disk()
    if os.environ.get("WALLET_QUALITY_ONLY") == "1":
        proven = sum(1 for p in profiles.values() if p.get("proven_pre_pump_wallet"))
        print(f"wallet quality build-only: {len(profiles)} profiles | proven pre-pump: {proven}")
    else:
        run_integrated_scanner()
