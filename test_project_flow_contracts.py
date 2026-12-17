"""Regression tests for exact-contract GMGN project-flow fallback."""
import scanner


def test_gmgn_project_flow_matches_chain_and_contract_not_symbol(monkeypatch):
    coin = {
        "symbol": "DUP",
        "platform": {"name": "Ethereum", "token_address": "0xAAA"},
    }
    history = {
        "0xWallet1": [
            {"chain": "eth", "address": "0xaaa", "symbol": "DUP",
             "timestamp": 1_800_000_000, "trade_timestamp": 1_800_000_000,
             "side": "buy", "amount_usd": 9000},
        ],
        "0xWallet2": [
            {"chain": "eth", "address": "0xwrong", "symbol": "DUP",
             "timestamp": 1_800_000_000, "trade_timestamp": 1_800_000_000,
             "side": "sell", "amount_usd": 50000},
        ],
        "0xWallet3": [
            {"chain": "base", "address": "0xaaa", "symbol": "DUP",
             "timestamp": 1_800_000_000, "trade_timestamp": 1_800_000_000,
             "side": "sell", "amount_usd": 50000},
        ],
    }
    monkeypatch.setattr(scanner, "_gmgn_history", lambda: history)
    scanner._GMGN_CONTRACT_FLOW_INDEX.clear()
    result = scanner.gmgn_flow_for_coin(coin, now_ts=1_800_000_100)
    assert result["flow_identity"] == "chain+contract"
    assert result["buyers_7d"] == 1
    assert result["sellers_7d"] == 0
    assert result["buy_volume_7d"] == 9000
    assert result["flow_matched_rows"] == 1


def test_symbol_only_rows_are_not_used_as_contract_flow(monkeypatch):
    coin = {
        "symbol": "DUP",
        "platform": {"name": "Ethereum", "token_address": "0xAAA"},
    }
    history = {
        "wallet": [
            {"chain": "", "address": "", "symbol": "DUP",
             "timestamp": 1_800_000_000, "trade_timestamp": 1_800_000_000,
             "side": "buy", "amount_usd": 9000},
        ],
    }
    monkeypatch.setattr(scanner, "_gmgn_history", lambda: history)
    scanner._GMGN_CONTRACT_FLOW_INDEX.clear()
    assert scanner.gmgn_flow_for_coin(coin, now_ts=1_800_000_100) == {}
