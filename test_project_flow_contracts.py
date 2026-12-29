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



def test_paper_trading_is_disabled_by_default(monkeypatch):
    monkeypatch.delenv("PAPER_TRADING_ENABLED", raising=False)
    assert scanner.paper_trading_is_enabled() is False


def test_paper_trading_requires_explicit_opt_in(monkeypatch):
    monkeypatch.setenv("PAPER_TRADING_ENABLED", "1")
    monkeypatch.setenv("PAPER_TRADING_KILL_SWITCH", "0")
    monkeypatch.setenv("EMERGENCY_STOP", "0")
    assert scanner.paper_trading_is_enabled() is True
    monkeypatch.setenv("PAPER_TRADING_ENABLED", "0")
    assert scanner.paper_trading_is_enabled() is False


def test_paper_emergency_stop_overrides_opt_in(monkeypatch):
    monkeypatch.setenv("PAPER_TRADING_ENABLED", "1")
    monkeypatch.setenv("PAPER_TRADING_KILL_SWITCH", "0")
    monkeypatch.setenv("EMERGENCY_STOP", "1")
    assert scanner.paper_trading_is_enabled() is False

def test_paper_kill_switch_defaults_on(monkeypatch):
    monkeypatch.setenv("PAPER_TRADING_ENABLED", "1")
    monkeypatch.delenv("PAPER_TRADING_KILL_SWITCH", raising=False)
    monkeypatch.setenv("EMERGENCY_STOP", "0")
    assert scanner.paper_trading_is_enabled() is False


def test_codex_receipt_gate_accepts_both_connector_login_forms():
    """The workflow trigger filter must match the in-script Codex author predicate."""
    workflow = (
        __import__("pathlib").Path(__file__).parent
        / ".github" / "workflows" / "codex-current-head-gate.yml"
    ).read_text(encoding="utf-8")
    assert "github.event.comment.user.login == 'chatgpt-codex-connector[bot]'" in workflow
    assert "github.event.comment.user.login == 'chatgpt-codex-connector'" in workflow
    assert "codex-review-receipt:v1" in workflow

def test_provider_layer_without_scoreable_project_metrics_gets_explicit_reason(monkeypatch):
    coin = {
        "symbol": "EMPTY",
        "platform": {"name": "Ethereum", "token_address": "0xAAA"},
    }
    monkeypatch.setattr(scanner, "project_layer_missing_reason", lambda _coin: "provider_not_queried")
    layers = [{
        "provider": "GoldRush",
        "holders": [],
        "buy_sell_ratio_7d": None,
        "buyers_7d": 0,
        "top5_holder_pct": 0.0,
        "top20_holder_pct": 0.0,
    }]
    assert scanner.project_layer_reason_for_layers(coin, layers) == "provider_no_project_evidence"


def test_project_layer_reason_is_none_when_confluence_has_scoreable_evidence():
    coin = {"symbol": "COVERED"}
    layers = [{
        "provider": "GoldRush",
        "top20_holder_pct": 12.5,
        "holders": [],
    }]
    assert scanner.project_layer_reason_for_layers(coin, layers) is None


def test_existing_provider_failure_reason_is_preserved_for_empty_metrics(monkeypatch):
    coin = {"symbol": "UNAVAILABLE"}
    monkeypatch.setattr(scanner, "project_layer_missing_reason", lambda _coin: "provider_unavailable")
    layers = [{"provider": "GoldRush", "buyers_7d": 0, "top5_holder_pct": 0}]
    assert scanner.project_layer_reason_for_layers(coin, layers) == "provider_unavailable"


def test_non_finite_project_metrics_are_not_scoreable_evidence(monkeypatch):
    coin = {"symbol": "MALFORMED"}
    monkeypatch.setattr(scanner, "project_layer_missing_reason", lambda _coin: "provider_not_queried")
    for value in (float("nan"), float("inf"), float("-inf")):
        layers = [{"provider": "GoldRush", "buyers_7d": value}]
        assert scanner.project_layer_reason_for_layers(coin, layers) == "provider_no_project_evidence"
