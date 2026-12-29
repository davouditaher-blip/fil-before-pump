"""Paper-trade feedback bridge for Fil Before Pump.

Aggregates closed PAPER_ONLY outcomes by wallet-evidence signature. This is
observational feedback only: it never changes live execution settings and
never places orders. The artifact is intended to become an input to later
wallet-quality calibration once the sample is large enough.
"""
from __future__ import annotations

import json
import os
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

PAPER = Path("paper_trades.json")
OUT = Path("wallet_paper_feedback.json")
MIN_SAMPLE = 5


def num(v, default=0.0):
    try:
        value = float(v)
        return value if value == value and abs(value) != float("inf") else default
    except (TypeError, ValueError, OverflowError):
        return default


def _accounted_return_pct(trade):
    """Return a finite net return only for explicitly accounted paper trades."""
    if not isinstance(trade, dict) or trade.get("accounting_status") != "ACCOUNTED":
        return None
    value = trade.get("net_pnl_pct")
    if value is None or isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if value != value or abs(value) == float("inf"):
        return None
    return value


def _wallet_identity(wallet):
    if isinstance(wallet, dict):
        explicit = str(wallet.get("identity") or "").strip().lower()
        if explicit:
            return explicit
        address = str(wallet.get("wallet") or "").strip().lower()
        chain = str(wallet.get("chain") or "unknown").strip().lower()
        return f"{chain}:{address}" if address else ""
    return str(wallet or "").strip().lower()


def _summarize(pnls, minimum):
    count = len(pnls)
    wins = sum(value > 0 for value in pnls)
    return {
        "closed_trades": count,
        "wins": wins,
        "losses": count - wins,
        "win_rate_pct": round(wins / count * 100.0, 2) if count else None,
        "avg_net_pnl_pct": round(sum(pnls) / count, 4) if count else None,
        "sample_status": "MEASURABLE" if count >= minimum else "INSUFFICIENT_SAMPLE",
    }


def build_feedback(data):
    """Build observational feedback from accounted net outcomes only."""
    if not isinstance(data, dict):
        raise ValueError("paper state must be an object")
    if data.get("mode") != "PAPER_ONLY" or data.get("orders_enabled") is not False:
        raise ValueError("wallet feedback requires explicit PAPER_ONLY mode and orders_enabled=false")
    closed = data.get("closed", [])
    if not isinstance(closed, list):
        raise ValueError("paper state closed collection must be a list")

    eligible = []
    excluded_unaccounted = 0
    excluded_invalid_net_return = 0
    for trade in closed:
        if not isinstance(trade, dict):
            excluded_unaccounted += 1
            continue
        if trade.get("accounting_status") != "ACCOUNTED":
            excluded_unaccounted += 1
            continue
        pnl = _accounted_return_pct(trade)
        if pnl is None:
            excluded_invalid_net_return += 1
            continue
        eligible.append((trade, pnl))

    groups = defaultdict(list)
    wallet_groups = defaultdict(list)
    for trade, pnl in eligible:
        symbol = str(trade.get("symbol") or "").upper()
        if not symbol:
            continue
        signature = (
            int(num(trade.get("wallet_proven")) > 0),
            int(num(trade.get("wallet_shared")) > 0),
            num(trade.get("wallet_conviction_score")) >= 18,
        )
        groups[signature].append(pnl)
        signal_wallets = trade.get("signal_wallets") or []
        if not isinstance(signal_wallets, list):
            continue
        for wallet in signal_wallets:
            identity = _wallet_identity(wallet)
            if identity:
                wallet_groups[identity].append(pnl)

    rows = []
    for signature, pnls in groups.items():
        rows.append({
            "evidence_signature": {
                "proven_wallet": bool(signature[0]),
                "shared_wallet": bool(signature[1]),
                "high_conviction": signature[2],
            },
            **_summarize(pnls, MIN_SAMPLE),
        })

    wallet_rows = []
    for identity, pnls in wallet_groups.items():
        wallet_rows.append({
            "wallet": identity,
            **_summarize(pnls, MIN_SAMPLE),
        })

    rows.sort(key=lambda row: row["closed_trades"], reverse=True)
    wallet_rows.sort(key=lambda row: row["closed_trades"], reverse=True)
    return {
        "mode": "PAPER_ONLY",
        "orders_enabled": False,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "closed_trade_count": len(closed),
        "accounted_feedback_trade_count": len(eligible),
        "excluded_unaccounted_trade_count": excluded_unaccounted,
        "excluded_invalid_net_return_count": excluded_invalid_net_return,
        "groups": rows,
        "wallets": wallet_rows,
        "minimum_group_sample": MIN_SAMPLE,
        "minimum_wallet_sample": MIN_SAMPLE,
        "performance_basis": "ACCOUNTED_NET_PNL_PCT_ONLY",
        "note": "Wallet-level feedback is observational and includes only explicitly ACCOUNTED paper trades with finite net_pnl_pct. Legacy or unaccounted trades never affect wallet statistics.",
    }


def main():
    if PAPER.exists():
        try:
            data = json.loads(PAPER.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"refusing to build wallet feedback from unreadable paper state: {PAPER}") from exc
    else:
        data = {"mode": "PAPER_ONLY", "orders_enabled": False, "closed": []}

    result = build_feedback(data)
    temporary = OUT.with_name(OUT.name + ".tmp")
    payload = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
    with temporary.open("w", encoding="utf-8") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(OUT)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
