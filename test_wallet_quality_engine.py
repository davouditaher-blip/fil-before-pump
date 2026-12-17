"""Regression tests for strict wallet quality and contract identity."""
import wallet_quality_engine as wqe


DAY = 86400
T0 = 1_700_000_000


def row(chain, address, ts, price, side="buy", usd=6000, symbol="SAME"):
    return {
        "chain": chain,
        "address": address,
        "symbol": symbol,
        "timestamp": ts,
        "trade_timestamp": ts,
        "price_usd": price,
        "amount_usd": usd,
        "side": side,
    }


def test_proven_requires_three_observed_entries_two_2x_hits_and_60_percent():
    rows = []
    for i, address in enumerate(("0xa", "0xb", "0xc")):
        ts = T0 + i * DAY * 20
        rows.append(row("eth", address, ts, 1.0, "buy", 6000, f"T{i}"))
        rows.append(row("eth", address, ts + DAY, 2.2, "sell", 6000, f"T{i}"))
    profile = wqe.build_profiles({"wallet": rows})["wallet"]
    assert profile["proven_pre_pump_wallet"] is True
    assert profile["historical_observed_entries"] == 3
    assert profile["historical_successful_entries"] == 3
    assert profile["historical_win_rate"] == 100.0
    assert profile["historical_proof_status"] == "PROVEN"


def test_forward_10_percent_score_alone_cannot_mark_wallet_proven():
    rows = []
    for i, address in enumerate(("0xa", "0xb", "0xc")):
        ts = T0 + i * DAY * 20
        rows.append(row("eth", address, ts, 1.0, "buy", 6000, f"T{i}"))
        rows.append(row("eth", address, ts + DAY, 1.2, "sell", 6000, f"T{i}"))
    profile = wqe.build_profiles({"wallet": rows})["wallet"]
    assert profile["forward_14d_hit_rate"] == 100.0
    assert profile["proven_pre_pump_wallet"] is False
    assert profile["historical_successful_entries"] == 0


def test_active_holdings_and_repeat_count_use_chain_contract_not_symbol():
    rows = [
        row("eth", "0xaaa", T0, 1.0, "buy", 7000, "DUP"),
        row("base", "0xbbb", T0 + 1, 1.0, "buy", 7000, "DUP"),
    ]
    profile = wqe.build_profiles({"wallet": rows})["wallet"]
    assert profile["repeat_asset_count"] == 2
    assert len(profile["asset_identities"]) == 2
    assert len(profile["active_asset_identities"]) == 2
    assert profile["active_assets"] == ["DUP"]
